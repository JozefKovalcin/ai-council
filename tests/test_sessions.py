from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from ai_council.preset_run import preset_stage_key, run_local_preset
from ai_council.providers import Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import DATABASE, SCHEMA_VERSION, LocalBudgetExhausted, SessionPaused, open_history, open_store
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, run_council, stage_order


class FixtureProvider:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {})


def downgrade_to_v12(connection):
    connection.executescript("""
        DROP TABLE IF EXISTS session_council_configs;
        ALTER TABLE rerun_drafts RENAME TO rerun_drafts_v13;
        CREATE TABLE rerun_drafts (
            session_id TEXT NOT NULL REFERENCES sessions(id),
            id INTEGER NOT NULL CHECK (id BETWEEN 2 AND 11),
            stage TEXT NOT NULL,
            state_revision INTEGER NOT NULL CHECK (state_revision >= 0),
            execution_revision INTEGER NOT NULL CHECK (execution_revision > 0),
            requirements_revision INTEGER CHECK (requirements_revision > 0),
            plan_data TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (session_id, id),
            UNIQUE (session_id, stage)
        );
        INSERT INTO rerun_drafts SELECT * FROM rerun_drafts_v13;
        DROP TABLE rerun_drafts_v13;
        PRAGMA user_version=12;
    """)


def downgrade_to_v11(connection):
    downgrade_to_v12(connection)
    connection.executescript("""
        DROP TABLE archived_steps;
        DROP TABLE archived_executions;
        ALTER TABLE execution_state DROP COLUMN rerun_started_at;
        ALTER TABLE execution_state DROP COLUMN rerun_draft_id;
        ALTER TABLE execution_state DROP COLUMN execution_revision;
        ALTER TABLE workflow_events DROP COLUMN execution_revision;
        CREATE TABLE local_attempts_v11 AS
            SELECT id, session_id, stage, ordinal, owner, outcome, created_at, finished_at FROM local_attempts;
        DROP TABLE local_attempts;
        ALTER TABLE local_attempts_v11 RENAME TO local_attempts;
        PRAGMA user_version=11;
    """)


class SessionTests(unittest.TestCase):
    def test_completed_preset_rerun_drafts_preserve_original_execution_and_ledger(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Private parser task."
        output = "Private parser output."
        requirements = manual_requirements(["Validate offline."])
        with open_store(path) as store:
            session_id = store.prepare(task, "gemma4:12b", requirements)
            with store.session(
                task, "gemma4:12b", None, hybrid=False, prepared_id=session_id, revision=1,
                workflow_version=LOCAL_ONLY_PRESET_WORKFLOW, pin_local_budget=True, context=8192, timeout=100,
            ) as (_, save):
                def dispatch(stage, prompt, _schema, _timeout):
                    attempt = save.reserve_local(preset_stage_key(stage))
                    text = output
                    if stage.node == "cross_examination":
                        text = '{"findings":[]}'
                    if stage.node == "final_verification":
                        targets = json.loads(prompt)["input"]["targets"]
                        text = json.dumps({"assessments": [
                            {"target_id": target["id"], "status": "covered", "reason": "Included.", "quote": output}
                            for target in targets
                        ]})
                    return Generation(text, stage.model, {}), attempt

                def checkpoint(step):
                    if step["stage"] == "synthesis":
                        step.pop("prompt_sha256")
                    save(step)

                run_local_preset(task, dispatch, requirements=requirements, checkpoint=checkpoint)
            original = store.get(session_id)
            original_events = store.workflow_events(session_id)
            stages = [step["stage"] for step in original["steps"]]
            state = original["execution"]["state_revision"]
            revision_args = {"expected_state_revision": state, "expected_execution_revision": 1}
            for wrong_revision in ({"expected_state_revision": state - 1}, {"expected_execution_revision": 2}):
                with self.assertRaisesRegex(ValueError, "session state changed"):
                    store.save_rerun_draft(session_id, stages[0], **(revision_args | wrong_revision))
            with store.connection:
                store.connection.execute("UPDATE execution_state SET owner='active' WHERE session_id=?", (session_id,))
            with self.assertRaisesRegex(ValueError, "active owner"):
                store.save_rerun_draft(session_id, stages[0], **revision_args)
            with store.connection:
                store.connection.execute("UPDATE execution_state SET owner=NULL WHERE session_id=?", (session_id,))
                store.connection.execute(
                    "INSERT INTO local_attempts(session_id, stage, ordinal, owner, outcome) VALUES (?,?,2,'active','reserved')",
                    (session_id, stages[0]),
                )
            with self.assertRaisesRegex(ValueError, "active reservation"):
                store.save_rerun_draft(session_id, stages[0], **revision_args)
            with store.connection:
                store.connection.execute("DELETE FROM local_attempts WHERE session_id=? AND outcome='reserved'", (session_id,))
            draft = store.save_rerun_draft(session_id, stages[0], **revision_args)
            self.assertEqual(draft["id"], 2)
            self.assertEqual(draft["retained"], [stages[1]])
            self.assertEqual(draft["invalidated"], [stages[0], *stages[2:]])
            self.assertEqual(draft["requirements_revision"], 1)
            self.assertEqual(draft["source_fingerprints"][stages[0]]["prompt_sha256"],
                             original["steps"][0]["prompt_sha256"])
            self.assertEqual(draft["source_fingerprints"][stages[0]]["local_attempt_id"],
                             original["steps"][0]["local_attempt_id"])
            self.assertEqual(draft["source_execution_settings"], {"context": 8192, "timeout": 100, "settings_pinned": 1})
            self.assertEqual({stage["context_budget"] for stage in draft["graph"]["stages"]}, {8192})
            self.assertIsNone(draft["source_fingerprints"]["synthesis"]["prompt_sha256"])
            serial = json.dumps(draft["graph"], sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(draft["graph_fingerprint"], sha256(serial).hexdigest())
            self.assertNotIn(task, json.dumps(draft))
            self.assertNotIn(output, json.dumps(draft))
            self.assertEqual(store.save_rerun_draft(session_id, stages[0], **revision_args), draft)
            ready = Barrier(2, timeout=5)

            def save_from_separate_connection():
                with open_store(path) as writer:
                    ready.wait()
                    return writer.save_rerun_draft(session_id, stages[1], **revision_args)

            with ThreadPoolExecutor(max_workers=2) as pool:
                concurrent_drafts = [pool.submit(save_from_separate_connection) for _ in range(2)]
                first, second = [future.result(timeout=10) for future in concurrent_drafts]
            self.assertEqual(first["id"], 3)
            self.assertEqual(first, second)
            for identifier in stages[2:]:
                store.save_rerun_draft(session_id, identifier, **revision_args)
            self.assertEqual([item["id"] for item in store.list_rerun_drafts(session_id)], list(range(2, 12)))
            self.assertEqual(store.get(session_id), original)
            self.assertEqual(store.workflow_events(session_id), original_events)
            final_draft = store.list_rerun_drafts(session_id)[-1]
            with self.assertRaisesRegex(ValueError, "lacks verified input"):
                with store.activate_rerun(session_id, final_draft["id"], **revision_args):
                    self.fail("A retained provider result with unknown input cannot be reused.")
            self.assertEqual(store.get(session_id), original)
            store.revise_requirements(session_id, 1, requirement_id="R001", interpretation="Validate only local inputs.")
            with self.assertRaisesRegex(ValueError, "approved requirements changed"):
                store.save_rerun_draft(session_id, stages[0], **revision_args)
        with open_history(path) as history:
            self.assertEqual(history.list_rerun_drafts(session_id)[0], draft)

    def test_rerun_keeps_the_same_budget_and_archives_the_original(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Design a parser."
        context = 16384
        calls = []

        def dispatch_with(save, answer):
            def dispatch(stage, _prompt, _schema, _timeout):
                key = preset_stage_key(stage)
                self.assertEqual(stage.context_budget, context)
                attempt = save.reserve_local(key)
                calls.append(key)
                output = answer
                if stage.node == "cross_examination":
                    output = '{"findings":[]}'
                elif stage.node == "final_verification":
                    output = json.dumps({"assessments": [{
                        "target_id": "task", "status": "covered", "reason": "Included.", "quote": answer,
                    }]})
                return Generation(output, stage.model, {}), attempt
            return dispatch

        with open_store(path) as store:
            with store.session(
                task, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True, context=context, timeout=100,
            ) as (session_id, save):
                run_local_preset(task, dispatch_with(save, "Write a parser."), checkpoint=save, context=context)
            with store.connection:
                store.connection.execute("""
                    UPDATE workflow_events
                    SET created_at=CASE WHEN kind='session_started' THEN '2026-01-02 12:00:00'
                                        ELSE '2026-01-02 12:00:40' END
                    WHERE session_id=?
                """, (session_id,))
            original = store.get(session_id)
            self.assertEqual(original["execution_timing"], {
                "started_at": "2026-01-02 12:00:00", "last_event_at": "2026-01-02 12:00:40",
            })
            original_calls = calls[:]
            lead, analyst = original_calls[:2]
            revision_args = {
                "expected_state_revision": original["execution"]["state_revision"],
                "expected_execution_revision": 1,
            }
            draft = store.save_rerun_draft(session_id, lead, **revision_args)
            self.assertEqual(draft["source_execution_settings"]["context"], context)
            self.assertEqual({stage["context_budget"] for stage in draft["graph"]["stages"]}, {context})
            legacy_path = path.with_name("before-rerun-v11.db")
            with closing(sqlite3.connect(legacy_path)) as db:
                store.connection.backup(db)
                downgrade_to_v11(db)
            before_preflight = legacy_path.read_bytes()
            with open_history(legacy_path) as history:
                self.assertEqual(history.validate_rerun_activation(session_id, draft["id"], **revision_args), {analyst})
            self.assertEqual(legacy_path.read_bytes(), before_preflight)
            with closing(sqlite3.connect(legacy_path)) as db, db:
                plan = json.loads(db.execute(
                    "SELECT plan_data FROM rerun_drafts WHERE session_id=? AND id=?", (session_id, draft["id"]),
                ).fetchone()[0])
                for stage in plan["graph"]["stages"]:
                    stage["context_budget"] = 8192
                canonical_graph = json.dumps(plan["graph"], sort_keys=True, separators=(",", ":")).encode()
                plan["graph_fingerprint"] = sha256(canonical_graph).hexdigest()
                db.execute(
                    "UPDATE rerun_drafts SET plan_data=? WHERE session_id=? AND id=?",
                    (json.dumps(plan), session_id, draft["id"]),
                )
            with open_history(legacy_path) as history:
                with self.assertRaisesRegex(ValueError, "differs from the current workflow definition"):
                    history.validate_rerun_activation(session_id, draft["id"], **revision_args)
            with store.connection:
                store.connection.execute(
                    "UPDATE execution_state SET local_call_limit=8 WHERE session_id=?", (session_id,),
                )
            with self.assertRaisesRegex(LocalBudgetExhausted, "cannot finish"):
                with store.activate_rerun(session_id, draft["id"], **revision_args):
                    self.fail("The original ledger cannot finish this rerun.")
            self.assertEqual(store.get(session_id)["execution"], original["execution"])
            self.assertIsNone(store.get(session_id, execution_revision=2))
            with store.connection:
                store.connection.execute(
                    "UPDATE execution_state SET local_call_limit=10 WHERE session_id=?", (session_id,),
                )
            with self.assertRaises(SessionPaused):
                with store.activate_rerun(session_id, draft["id"], **revision_args) as (active, save):
                    self.assertEqual(active["steps"], [])
                    self.assertEqual(active["execution"]["execution_revision"], 2)
                    self.assertEqual(active["execution"]["context"], context)
                    self.assertEqual(active["inherited_steps"], {analyst: original["steps"][1]})

                    def pause_after_dispatch(stage, prompt, schema, timeout):
                        result = dispatch_with(save, "Validate CSV.")(stage, prompt, schema, timeout)
                        self.assertTrue(store.request_pause(session_id))
                        return result

                    run_local_preset(
                        task, pause_after_dispatch, checkpoint=save, inherited_steps=active["inherited_steps"],
                        inherit_checkpoint=save.inherit, context=context,
                    )
        with open_store(path) as store:
            paused = store.get(session_id)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual([step["stage"] for step in paused["steps"]], [lead])
            with self.assertRaisesRegex(ValueError, "context and timeout are pinned"):
                with store.resume(session_id, expected_execution_revision=2, context=8192):
                    self.fail("An extended-context rerun cannot resume at the default context.")
            self.assertEqual(store.get(session_id), paused)
            with store.resume(session_id, expected_execution_revision=2) as (active, save):
                with self.assertRaisesRegex(ValueError, "cannot reserve"):
                    save.reserve_local(analyst)
                run_local_preset(
                    task, dispatch_with(save, "Validate CSV."), checkpoint=save, completed_steps=active["steps"],
                    inherited_steps=active["inherited_steps"], inherit_checkpoint=save.inherit, context=context,
                )
            with store.connection:
                store.connection.execute("""
                    UPDATE workflow_events
                    SET created_at=CASE WHEN kind='rerun_started' THEN '2026-01-03 14:00:00'
                                        ELSE '2026-01-03 14:00:25' END
                    WHERE session_id=? AND execution_revision=2
                """, (session_id,))
            complete = store.get(session_id)
            self.assertEqual(complete["status"], "complete")
            self.assertEqual(complete["execution_timing"], {
                "started_at": "2026-01-03 14:00:00", "last_event_at": "2026-01-03 14:00:25",
            })
            self.assertEqual(complete["final"], "Validate CSV.")
            self.assertEqual(calls, original_calls + [stage for stage in original_calls if stage != analyst])
            self.assertEqual(complete["local_usage"]["charged"], 9)
            self.assertEqual(complete["steps"][1], {**original["steps"][1], "inherited_from_revision": 1})
            attempts = complete["local_usage"]["attempts"]
            self.assertEqual([attempt["ordinal"] for attempt in attempts if attempt["stage"] == lead], [1, 1])
            self.assertEqual([attempt["execution_revision"] for attempt in attempts], [1] * 5 + [2] * 4)
            successor_args = {
                "expected_state_revision": complete["execution"]["state_revision"],
                "expected_execution_revision": 2,
            }
            v12 = path.with_name("completed-successor-v12.db")
            with closing(sqlite3.connect(v12)) as db:
                store.connection.backup(db)
                downgrade_to_v12(db)
        v12_before = v12.read_bytes()
        with open_history(v12) as history:
            self.assertEqual(history.schema_version, 12)
            self.assertEqual(history.get(session_id), complete)
            self.assertEqual(history.list_rerun_drafts(session_id), [draft])
        self.assertEqual(v12.read_bytes(), v12_before)
        with open_store(v12) as store:
            self.assertEqual(store.schema_version, SCHEMA_VERSION)
            self.assertEqual(store.get(session_id), complete)
            new_lead_draft = store.save_rerun_draft(session_id, lead, **successor_args)
            self.assertNotEqual(new_lead_draft["id"], draft["id"])
            self.assertEqual(new_lead_draft["execution_revision"], 2)
            self.assertEqual(store.save_rerun_draft(session_id, lead, **successor_args), new_lead_draft)
            with self.assertRaisesRegex(ValueError, "no longer matches the source execution"):
                store.validate_rerun_activation(session_id, draft["id"], **successor_args)
            with self.assertRaisesRegex(LocalBudgetExhausted, "cannot finish"):
                store.validate_rerun_activation(session_id, new_lead_draft["id"], **successor_args)
            final_draft = store.save_rerun_draft(session_id, "final_verification", **successor_args)
            origin_attempt = original["steps"][1]["local_attempt_id"]
            with store.connection:
                store.connection.execute("UPDATE local_attempts SET outcome='failed' WHERE id=?", (origin_attempt,))
            with self.assertRaisesRegex(ValueError, "lacks verified input and attempt provenance"):
                store.validate_rerun_activation(session_id, final_draft["id"], **successor_args)
            with store.connection:
                store.connection.execute("UPDATE local_attempts SET outcome='succeeded' WHERE id=?", (origin_attempt,))
            with self.assertRaises(SessionPaused):
                with store.activate_rerun(session_id, final_draft["id"], **successor_args) as (active, save):
                    self.assertEqual(active["execution"]["execution_revision"], 3)
                    self.assertEqual(active["inherited_steps"][analyst], complete["steps"][1])

                    def pause_after_analyst(step):
                        if step["stage"] == analyst:
                            self.assertTrue(store.request_pause(session_id, expected_execution_revision=3))
                        save.inherit(step)

                    run_local_preset(
                        task, dispatch_with(save, "Validate CSV."), checkpoint=save, context=context,
                        inherited_steps=active["inherited_steps"], inherit_checkpoint=pause_after_analyst,
                    )
        with open_store(v12) as store:
            with store.resume(session_id, expected_execution_revision=3) as (active, save):
                run_local_preset(
                    task, dispatch_with(save, "Validate CSV."), checkpoint=save, context=context,
                    completed_steps=active["steps"], inherited_steps=active["inherited_steps"],
                    inherit_checkpoint=save.inherit,
                )
            latest = store.get(session_id)
            self.assertEqual(latest["status"], "complete")
            self.assertEqual(latest["steps"][1], {**original["steps"][1], "inherited_from_revision": 2})
            self.assertEqual(latest["local_usage"]["charged"], 10)
            self.assertEqual(latest["local_usage"]["attempts"][-1]["execution_revision"], 3)
            self.assertEqual(calls, original_calls + [stage for stage in original_calls if stage != analyst]
                             + ["final_verification"])
            self.assertEqual(store.get(session_id, execution_revision=1), {**original, "archived_execution": True})
            self.assertEqual(store.get(session_id, execution_revision=2), {**complete, "archived_execution": True})
        [backup] = path.parent.glob(f"completed-successor-v12.before-v12-to-v{SCHEMA_VERSION}-*.sqlite3")
        with open_history(backup) as history:
            self.assertEqual(history.get(session_id), complete)
            self.assertEqual(history.list_rerun_drafts(session_id), [draft])
        with open_history(path) as history:
            self.assertEqual(history.get(session_id, execution_revision=1), {**original, "archived_execution": True})

    def test_v9_through_v11_migrate_without_changing_original_history(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        for version in (9, 10, 11):
            with self.subTest(version=version):
                path = directory / f"v{version}.db"
                with open_store(path) as store, store.session(
                    "task", "fixture", None, hybrid=False, pin_local_budget=version >= 10,
                ) as (session_id, save):
                    run_council("task", FixtureProvider("proposal", '{"findings":[]}', "final"), checkpoint=save,
                                before_local=save.reserve_local if version >= 10 else None)
                with closing(sqlite3.connect(path)) as db, db:
                    downgrade_to_v11(db)
                    if version < 11:
                        db.execute("DROP TABLE rerun_drafts")
                    if version == 9:
                        db.execute("DROP TABLE local_attempts")
                        db.execute("ALTER TABLE execution_state DROP COLUMN local_call_limit")
                    db.execute(f"PRAGMA user_version={version}")
                before = path.read_bytes()
                with open_history(path) as history:
                    self.assertEqual(history.schema_version, version)
                    original = history.get(session_id)
                    self.assertEqual(original["local_usage"]["charged"], 3 if version >= 10 else None)
                    self.assertEqual(history.list_rerun_drafts(session_id), [])
                self.assertEqual(path.read_bytes(), before)
                with open_store(path) as store:
                    self.assertEqual(store.schema_version, SCHEMA_VERSION)
                    self.assertEqual(store.get(session_id), original)
                    self.assertEqual(store.list_rerun_drafts(session_id), [])
                [backup] = directory.glob(f"v{version}.before-v{version}-to-v{SCHEMA_VERSION}-*.sqlite3")
                with open_history(backup) as history:
                    self.assertEqual(history.schema_version, version)
                    self.assertEqual(history.get(session_id), original)

    def test_failed_agent_replacement_inherits_prefix_and_resumes_with_shared_budget(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Design a parser."
        replacement_model = "mimo-v2.6:9b"
        dispatched = []

        def dispatch_with(save, fail=False):
            def dispatch(stage, _prompt, _schema, _timeout):
                key = preset_stage_key(stage)
                attempt = save.reserve_local(key)
                dispatched.append((key, stage.model))
                if fail and len(dispatched) == 2:
                    raise ProviderError("Generation failed.", stage=key, outcome="failed")
                output = {
                    "cross_examination": '{"findings":[]}',
                    "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                          '"reason":"Included.","quote":"Write a parser."}]}',
                }.get(stage.node, "Write a parser.")
                return Generation(output, stage.model, {}), attempt
            return dispatch

        with open_store(path) as store:
            with self.assertRaises(ProviderError), store.session(
                task, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True, context=16384, timeout=100,
            ) as (session_id, save):
                run_local_preset(task, dispatch_with(save, fail=True), checkpoint=save, context=16384)
            original = store.get(session_id)
            lead, failed = [stage for stage, _ in dispatched]
            preview = store.replacement_preview(session_id)
            self.assertEqual(preview["stage"], failed)
            self.assertEqual(preview["model"], dispatched[1][1])
            self.assertEqual(preview["attempt_id"], original["local_usage"]["attempts"][-1]["id"])
            args = {
                "stage": failed, "model": replacement_model, "attempt_id": preview["attempt_id"],
                "expected_state_revision": preview["state_revision"], "expected_execution_revision": 1,
            }
            self.assertEqual(store.validate_replacement_activation(session_id, **args), {lead})
            v11 = path.with_name("failed-original-v11.db")
            with closing(sqlite3.connect(v11)) as db:
                store.connection.backup(db)
                downgrade_to_v11(db)
            before_preflight = v11.read_bytes()
            with open_history(v11) as history:
                self.assertEqual(history.replacement_preview(session_id), preview)
                self.assertEqual(history.validate_replacement_activation(session_id, **args), {lead})
            self.assertEqual(v11.read_bytes(), before_preflight)
            with self.assertRaisesRegex(ValueError, "different installed model"):
                store.validate_replacement_activation(session_id, **(args | {"model": preview["model"]}))
            with self.assertRaisesRegex(ValueError, "failed attempt or session state changed"):
                with store.activate_replacement(session_id, **(args | {"attempt_id": preview["attempt_id"] - 1})):
                    self.fail("A stale failed attempt cannot be replaced.")
            self.assertEqual(store.get(session_id), original)
            self.assertEqual(store.list_rerun_drafts(session_id), [])
            with self.assertRaises(SessionPaused):
                with store.activate_replacement(session_id, **args) as (active, save):
                    self.assertEqual(active["replacement"], {"stage": failed, "model": replacement_model})
                    self.assertEqual(active["replacement_source"]["agent_slot"], preview["agent_slot"])

                    def pause_at_inheritance(step):
                        self.assertFalse(store.request_pause(session_id, expected_execution_revision=1))
                        self.assertTrue(store.request_pause(session_id, expected_execution_revision=2))
                        save.inherit(step)

                    run_local_preset(
                        task, dispatch_with(save), checkpoint=save, inherited_steps=active["inherited_steps"],
                        inherit_checkpoint=pause_at_inheritance, context=16384, replacement=active["replacement"],
                    )
        with open_store(path) as store:
            paused = store.get(session_id)
            self.assertEqual(paused["status"], "paused")
            self.assertFalse(store.cancel_paused(session_id, expected_execution_revision=1))
            self.assertEqual(store.get(session_id), paused)
            self.assertEqual(paused["local_usage"]["charged"], 2)
            self.assertEqual(paused["steps"], [{**original["steps"][0], "inherited_from_revision": 1}])
            with store.resume(session_id, expected_execution_revision=2) as (active, save):
                run_local_preset(
                    task, dispatch_with(save), checkpoint=save, completed_steps=active["steps"],
                    inherited_steps=active["inherited_steps"], inherit_checkpoint=save.inherit,
                    context=16384, replacement=active["replacement"],
                )
            result = store.get(session_id)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["local_usage"]["charged"], 6)
            self.assertEqual(dispatched[2], (failed, replacement_model))
            self.assertEqual([attempt["ordinal"] for attempt in result["local_usage"]["attempts"]
                              if attempt["stage"] == failed], [1, 1])
            self.assertEqual(store.get(session_id, execution_revision=1), {**original, "archived_execution": True})
            successor_args = {
                "expected_state_revision": result["execution"]["state_revision"],
                "expected_execution_revision": 2,
            }
            blocked = store.save_rerun_draft(session_id, failed, **successor_args)
            with self.assertRaisesRegex(ValueError, "invalidate the approved replacement stage"):
                store.validate_rerun_activation(session_id, blocked["id"], **successor_args)
            draft = store.save_rerun_draft(session_id, "final_verification", **successor_args)
            with store.activate_rerun(session_id, draft["id"], **successor_args) as (active, save):
                self.assertEqual(active["replacement"], result["replacement"])
                self.assertEqual(active["replacement_source"], result["replacement_source"])
                run_local_preset(
                    task, dispatch_with(save), checkpoint=save, context=16384, replacement=active["replacement"],
                    inherited_steps=active["inherited_steps"], inherit_checkpoint=save.inherit,
                )
            latest = store.get(session_id)
            self.assertEqual(latest["status"], "complete")
            self.assertEqual(latest["local_usage"]["charged"], 7)
            self.assertEqual(latest["replacement"], result["replacement"])
            self.assertEqual(store.get(session_id, execution_revision=2), {**result, "archived_execution": True})

    def test_optional_replacement_cannot_be_skipped_after_its_retry_spends_the_budget(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Design a parser that validates CSV offline."

        def dispatch_with(save):
            def dispatch(stage, _prompt, _schema, _timeout):
                key = preset_stage_key(stage)
                attempt = save.reserve_local(key)
                if stage.node == "rebuttal":
                    raise ProviderError("Generation failed.", stage=key, outcome="failed")
                output = "Validate CSV offline."
                if stage.node == "cross_examination":
                    output = json.dumps({"findings": [{
                        "category": "requirement_gap", "severity": "important", "requirement_ids": [],
                        "source": "task", "quote": "validates CSV offline",
                        "summary": "Include a network-disabled check.",
                        "recommendation": "Test with networking disabled.",
                    }]})
                return Generation(output, stage.model, {}), attempt
            return dispatch

        with open_store(path) as store:
            with self.assertRaises(ProviderError), store.session(
                task, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True, context=8192, timeout=100,
            ) as (session_id, save):
                run_local_preset(task, dispatch_with(save), checkpoint=save)
            for _ in range(3):
                with self.assertRaises(ProviderError), store.resume(session_id) as (saved, save):
                    run_local_preset(task, dispatch_with(save), checkpoint=save, completed_steps=saved["steps"])
            original = store.get(session_id)
            self.assertEqual(original["local_usage"]["remaining"], 3)
            preview = store.replacement_preview(session_id)
            self.assertTrue(preview["stage"].startswith("rebuttal:"))
            args = {
                "stage": preview["stage"], "model": "mimo-v2.6:9b", "attempt_id": preview["attempt_id"],
                "expected_state_revision": preview["state_revision"], "expected_execution_revision": 1,
            }
            with self.assertRaises(ProviderError), store.activate_replacement(session_id, **args) as (active, save):
                for step in active["inherited_steps"].values():
                    save.inherit(step)
                with self.assertRaisesRegex(ValueError, "required Local Only stage cannot be skipped"):
                    save({"stage": preview["stage"], "skip_reason": "local_budget"})
                run_local_preset(
                    task, dispatch_with(save), checkpoint=save, completed_steps=store.get(session_id)["steps"],
                    inherited_steps=active["inherited_steps"], inherit_checkpoint=save.inherit,
                    replacement=active["replacement"],
                )
            failed = store.get(session_id)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["local_usage"]["remaining"], 2)
            self.assertEqual(failed["local_usage"]["charged"], 8)
            with self.assertRaisesRegex(LocalBudgetExhausted, "cannot finish"), store.resume(session_id):
                self.fail("The approved replacement has no remaining call slot.")
            self.assertEqual(store.get(session_id), failed)
            self.assertEqual(store.get(session_id, execution_revision=1), {**original, "archived_execution": True})

    def test_problem_solving_keeps_unsupported_citations_separate_in_history(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Compare offline validation options."
        review = json.dumps({"findings": [{
            "category": "requirement_gap", "severity": "critical", "requirement_ids": [],
            "source": "task", "quote": "Invented task excerpt", "summary": "Check the offline path.",
            "recommendation": "Test with no network.",
        }]})
        assessment = '{"assessments":[{"target_id":"task","status":"covered",' \
                     '"reason":"Included.","quote":"Invented coverage excerpt"}]}'
        model = FixtureProvider("Draft", review, "Prefer streaming validation.", assessment)
        with open_store(path) as store:
            with store.session(
                task, "gpt-oss:20b", None, hybrid=False, workflow_version=PROBLEM_SOLVING_WORKFLOW,
                pin_local_budget=True,
            ) as (session_id, save):
                result = run_council(task, model, checkpoint=save, workflow_version=PROBLEM_SOLVING_WORKFLOW)
            saved = store.get(session_id)
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(saved["findings"], [])
        self.assertEqual(saved["rejected_findings"], result["rejected_findings"])
        self.assertEqual(saved["final_verification"]["status"], "unresolved")
        self.assertEqual(saved["final"], "Prefer streaming validation.")

    def test_local_only_preset_checkpoints_resume_without_repeating_calls(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Design a parser."
        models = []

        def dispatch_with(save):
            def dispatch(stage, _prompt, _schema, _timeout):
                attempt = save.reserve_local(preset_stage_key(stage))
                models.append(stage.model)
                response = {
                    "cross_examination": '{"findings":[]}',
                    "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                          '"reason":"Parser specified.","quote":"Write a parser."}]}',
                }.get(stage.node, "Write a parser.")
                return Generation(response, stage.model, {}), attempt
            return dispatch

        with open_store(path) as store, self.assertRaises(SessionPaused):
            with store.session(
                task, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True,
            ) as (session_id, save):
                def pause_after_dispatch(stage, prompt, schema, timeout):
                    result = dispatch_with(save)(stage, prompt, schema, timeout)
                    with open_store(path) as control:
                        self.assertTrue(control.request_pause(session_id))
                    return result

                run_local_preset(task, pause_after_dispatch, checkpoint=save)

        with open_store(path) as store:
            paused = store.get(session_id)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["local_usage"]["remaining"], 9)
            with store.resume(session_id) as (saved, save):
                run_local_preset(task, dispatch_with(save), checkpoint=save, completed_steps=saved["steps"])
            completed = store.get(session_id)
            self.assertEqual(completed["status"], "complete")
            self.assertEqual(completed["template"], "master_prompt")
            self.assertEqual(completed["preset"], "local_only")
            self.assertEqual(completed["final"], "Write a parser.")
            self.assertEqual(completed["final_verification"]["status"], "covered")
            self.assertEqual(completed["converged_at_round"], 1)
            self.assertEqual(tuple(step["stage"] for step in completed["steps"]),
                             stage_order(False, LOCAL_ONLY_PRESET_WORKFLOW))
            self.assertEqual(completed["local_usage"]["remaining"], 5)
        self.assertEqual(models, ["gemma4:12b", "gpt-oss:20b", "gpt-oss:20b", "gemma4:12b", "gpt-oss:20b"])

    def test_pause_commits_checkpoint_and_resumes_once_with_pinned_context(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as store, self.assertRaises(SessionPaused):
            with store.session("task", "fixture", None, hybrid=False, context=16384) as (session_id, old_save):
                with open_store(path) as control:
                    self.assertTrue(control.request_pause(session_id))
                    self.assertEqual(control.get(session_id)["status"], "pausing")
                old_save({"stage": "ollama_proposal", "provider": "ollama", "text": "saved"})

        with open_store(path) as resumed, open_store(path) as competitor:
            resumed.mark_interrupted()
            previous = resumed.get(session_id)
            self.assertEqual(previous["status"], "paused")
            self.assertEqual(previous["execution"]["context"], 16384)
            revision = previous["execution"]["state_revision"]
            with resumed.resume(session_id, expected_state_revision=revision, expected_execution_revision=1) as (saved, save):
                with self.assertRaisesRegex(ValueError, "state changed"), competitor.resume(
                    session_id, expected_state_revision=revision,
                ):
                    self.fail("A competing resume obtained the same execution.")
                run_council("task", FixtureProvider('{"findings":[]}', "final"), checkpoint=save,
                            completed_steps=saved["steps"])
            self.assertEqual(resumed.get(session_id)["status"], "complete")
            self.assertEqual([event["kind"] for event in resumed.workflow_events(session_id)], [
                "session_started", "pause_requested", "stage_completed", "session_paused", "session_resumed",
                "stage_completed", "stage_completed",
            ])
            self.assertEqual([event["sequence"] for event in resumed.workflow_events(session_id, after=4)], [5, 6, 7])

    def test_legacy_resume_records_settings_and_fences_old_callback_on_the_same_store(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as store:
            with store.session("task", "fixture", None, hybrid=False) as (session_id, old_save):
                old_save({"stage": "ollama_proposal", "provider": "ollama", "text": "saved"})
            store.mark_interrupted()
            with self.assertRaises(ProviderError), store.resume(session_id, context=16384, timeout=33) as (saved, _):
                self.assertEqual(saved["execution"]["context"], 16384)
                with self.assertRaisesRegex(ValueError, "active session"):
                    old_save({"stage": "cross_examination", "provider": "ollama", "text": "stale"})
                raise ProviderError("fixture failure")
            self.assertEqual(store.get(session_id)["execution"]["timeout"], 33)
            with store.resume(session_id, context=8192) as (saved, _):
                self.assertEqual(saved["execution"]["context"], 8192)
                self.assertEqual(saved["execution"]["timeout"], 33)

    def test_recovery_fences_an_old_worker_and_keeps_unmatched_cloud_reservation(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as old, old.session("task", "fixture", "cloud", hybrid=True) as (session_id, save):
            save({"stage": "ollama_proposal", "provider": "ollama", "text": "local"})
            old.reserve_cloud(session_id, "codex_proposal")
            with open_store(path) as recovered:
                recovered.mark_interrupted()
                with self.assertRaisesRegex(ValueError, "without a checkpoint"), recovered.resume(session_id, allow_cloud=True):
                    self.fail("An ambiguous cloud attempt was retried.")
            with self.assertRaisesRegex(ValueError, "active session"):
                save({"stage": "codex_proposal", "provider": "codex", "text": "late"})
        with open_history(path) as history:
            session = history.get(session_id)
            self.assertEqual(session["status"], "interrupted")
            self.assertEqual(session["cloud_usage"]["attempted_stages"], ["codex_proposal"])

    def test_v5_remains_readable_and_migration_preserves_recoverable_backup(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        path = directory / "council.db"
        with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as (session_id, save):
            run_council("task", FixtureProvider("proposal", '{"findings":[]}', "legacy final"), checkpoint=save)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE session_council_configs")
            db.execute("DROP TABLE archived_steps")
            db.execute("DROP TABLE archived_executions")
            db.execute("DROP TABLE rerun_drafts")
            db.execute("DROP TABLE local_attempts")
            db.execute("DROP TABLE session_contexts")
            db.execute("DROP TABLE project_contexts")
            db.execute("DROP TABLE session_agent_catalog")
            db.execute("DROP TABLE agent_catalog")
            db.execute("DROP TABLE evidence_sources")
            db.execute("DROP TABLE evidence_claims")
            db.execute("DROP TABLE workflow_events")
            db.execute("DROP TABLE execution_state")
            db.execute("PRAGMA user_version=5")
        untouched = path.read_bytes()
        with open_history(path) as history:
            self.assertEqual(history.get(session_id)["final"], "legacy final")
            self.assertEqual(history.get(session_id)["execution_timing"], {"started_at": None, "last_event_at": None})
        self.assertEqual(path.read_bytes(), untouched)

        with open_store(path) as migrated:
            self.assertEqual(migrated.connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(migrated.get(session_id)["final"], "legacy final")
            self.assertIsNone(migrated.get(session_id)["execution"]["context"])
            with migrated.connection:
                migrated.connection.execute("""
                    INSERT INTO workflow_events(session_id, sequence, kind, status)
                    VALUES (?, 1, 'stage_completed', 'complete')
                """, (session_id,))
            self.assertEqual(migrated.get(session_id)["execution_timing"], {"started_at": None, "last_event_at": None})
        [backup] = directory.glob(f"council.before-v5-to-v{SCHEMA_VERSION}-*.sqlite3")
        restored = directory / "restore.sqlite3"
        with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored)) as target:
            source.backup(target)
            self.assertEqual(target.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])
        with open_history(restored) as history:
            self.assertEqual(history.schema_version, 5)
            self.assertEqual(history.get(session_id)["final"], "legacy final")

    def test_completed_session_reopens_with_ordered_stages(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as session:
                session_id, save = session
                result = run_council("task", FixtureProvider("proposal", '{"findings":[]}', "final"), checkpoint=save)
            with open_store(path) as store:
                recorded = store.get(session_id)
                self.assertEqual(store.recent()[0]["id"], session_id)
            self.assertEqual(recorded["status"], "complete")
            self.assertEqual(recorded["steps"], result["steps"])
            self.assertEqual(recorded["final"], "final")

    def test_failed_or_cancelled_session_preserves_completed_stage(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            cases = [
                (ProviderError("failed"), "failed"),
                (KeyboardInterrupt(), "cancelled"),
                (OSError("private filesystem path"), "failed"),
            ]
            for error, status in cases:
                with self.subTest(status=status), open_store(path) as store:
                    with self.assertRaises(type(error)):
                        with store.session("task", "fixture", None, hybrid=False) as session:
                            session_id, save = session
                            save({"stage": "ollama_proposal", "text": "first stage"})
                            raise error
                    saved = store.get(session_id)
                    self.assertEqual(saved["status"], status)
                    self.assertEqual(len(saved["steps"]), 1)
                    self.assertIsNone(saved["final"])
                    self.assertNotIn("private filesystem path", saved["error"] or "")

    def test_interrupted_session_keeps_saved_work(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as session:
                session_id, save = session
                save({"stage": "ollama_proposal", "text": "first stage"})
            with open_store(path) as store:
                store.mark_interrupted()
                saved = store.get(session_id)
            self.assertEqual(saved["status"], "interrupted")
            self.assertEqual(len(saved["steps"]), 1)

    def test_default_database_stays_inside_repository_storage(self):
        self.assertEqual(DATABASE, Path(__file__).resolve().parents[1] / ".council-local" / "council.sqlite3")

    def test_declines_to_modify_newer_database(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            conn = sqlite3.connect(path)
            try:
                newer_version = SCHEMA_VERSION + 1
                conn.execute(f"PRAGMA user_version={newer_version}")
                with self.assertRaisesRegex(ValueError, "schema"):
                    with open_store(path):
                        self.fail("Opened an unsupported schema.")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], newer_version)
            finally:
                conn.close()

    def test_declines_to_initialize_an_unrelated_unversioned_database(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "other.db"
            conn = sqlite3.connect(path)
            try:
                with conn:
                    conn.execute("CREATE TABLE unrelated (message TEXT)")
                    conn.execute("INSERT INTO unrelated VALUES ('data')")
                with self.assertRaisesRegex(ValueError, "schema"):
                    with open_store(path):
                        self.fail("Opened an unrelated database.")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT message FROM unrelated").fetchone()[0], "data")
            finally:
                conn.close()

    def test_v13_migrates_to_v14_and_v7_session_persists_resumes_and_blocks_ambiguous_cloud(self):
        from ai_council.workflow import CONFIGURABLE_COUNCIL_WORKFLOW, normalize_council_config

        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        v13_path = directory / "v13.db"
        with open_store(v13_path) as store, store.session("legacy task", "fixture", None, hybrid=False) as (old_id, save):
            run_council("legacy task", FixtureProvider("proposal", '{"findings":[]}', "legacy final"), checkpoint=save)
        with closing(sqlite3.connect(v13_path)) as db, db:
            db.execute("DROP TABLE session_council_configs")
            db.execute("PRAGMA user_version=13")
        before = v13_path.read_bytes()
        with open_history(v13_path) as history:
            self.assertEqual(history.schema_version, 13)
            self.assertEqual(history.get(old_id)["final"], "legacy final")
        self.assertEqual(v13_path.read_bytes(), before)

        config = normalize_council_config(
            {
                "template": "master_prompt",
                "main_brain": {"provider": "claude", "model": "sonnet"},
                "council_members": [{"provider": "gemini", "model": "gemini-2.5-pro", "role": "proposer"}],
            },
            local_model="fixture",
        )
        with open_store(v13_path) as store:
            self.assertEqual(store.schema_version, SCHEMA_VERSION)
            self.assertEqual(store.get(old_id)["final"], "legacy final")
            with self.assertRaises(ProviderError):
                with store.session(
                    "multi task", "fixture", None, hybrid=True,
                    workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW, council_config=config,
                    pin_local_budget=True,
                ) as (sid, save):
                    def cloud_fail(stage, provider, model, _effort):
                        class FailAfterProposal:
                            def generate(self, prompt, *, format_schema=None):
                                if stage == "cloud_proposal:gemini":
                                    return Generation("Gemini proposal.", model, {})
                                raise ProviderError("Claude interrupted after dispatch.")
                        return FailAfterProposal()

                    run_council(
                        "multi task",
                        FixtureProvider("Local proposal.", '{"findings":[]}'),
                        None,
                        lambda _prompt: None,
                        checkpoint=save,
                        before_cloud=save.reserve_cloud,
                        before_local=save.reserve_local,
                        workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW,
                        council_config=config,
                        cloud_factory=cloud_fail,
                    )
            saved = store.get(sid)
            self.assertEqual(saved["status"], "failed")
            self.assertEqual(saved["council_config"], config)
            self.assertEqual(store.recent()[0]["council_config"], config)
            self.assertEqual(saved["cloud_usage"]["attempted_stages"], ["cloud_proposal:gemini", "synthesis"])
            with self.assertRaisesRegex(ValueError, "without a checkpoint"), store.resume(sid, allow_cloud=True):
                self.fail("Ambiguous Claude attempt was retried.")

        [backup] = directory.glob(f"v13.before-v13-to-v{SCHEMA_VERSION}-*.sqlite3")
        with open_history(backup) as history:
            self.assertEqual(history.schema_version, 13)
            self.assertEqual(history.get(old_id)["final"], "legacy final")

        v7_resume = directory / "v7-resume.db"
        with open_store(v7_resume) as store:
            with self.assertRaises(ProviderError):
                with store.session(
                    "resume task", "fixture", None, hybrid=True,
                    workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW, council_config=config,
                    pin_local_budget=True,
                ) as (rid, save):
                    def cloud_ok(_stage, _provider, model, _effort):
                        return Generation("Gemini proposal.", model, {})

                    def make_cloud(_stage, _provider, model, _effort):
                        class Ok:
                            def generate(self, prompt, *, format_schema=None):
                                return Generation("Gemini proposal.", model, {})
                        return Ok()

                    run_council(
                        "resume task",
                        FixtureProvider("Local proposal.", ProviderError("Local review stopped.", outcome="failed")),
                        None,
                        lambda _prompt: None,
                        checkpoint=save,
                        before_cloud=save.reserve_cloud,
                        before_local=save.reserve_local,
                        workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW,
                        council_config=config,
                        cloud_factory=make_cloud,
                    )
            with store.resume(rid, allow_cloud=True) as (active, save):
                synthesis_text = "Merged final prompt."
                verification = json.dumps({"assessments": [
                    {"target_id": "task", "status": "covered", "reason": "Covered.", "quote": synthesis_text},
                ]})

                def make_synth(_stage, _provider, model, _effort):
                    class Synth:
                        def generate(self, prompt, *, format_schema=None):
                            return Generation(synthesis_text, model, {})
                    return Synth()

                result = run_council(
                    "resume task",
                    FixtureProvider('{"findings":[]}', verification),
                    None,
                    lambda _prompt: None,
                    checkpoint=save,
                    completed_steps=active["steps"],
                    before_cloud=save.reserve_cloud,
                    before_local=save.reserve_local,
                    workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW,
                    council_config=active["council_config"],
                    cloud_factory=make_synth,
                )
            self.assertEqual(result["final"], synthesis_text)
            final_saved = store.get(rid)
            self.assertEqual(final_saved["status"], "complete")
            self.assertEqual(final_saved["cloud_usage"]["attempted_stages"], ["cloud_proposal:gemini", "synthesis"])
