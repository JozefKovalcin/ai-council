"""Manage the residency of one Ollama model under the caller's workload lock."""

from contextlib import contextmanager
import logging

from .providers import Ollama, ProviderError
from .workload import WorkloadBusy


log = logging.getLogger(__name__)


def _running_model(controller):
    try:
        models = controller.running_models()
    except ProviderError as error:
        raise ProviderError(
            str(error), code=error.code, retryable=error.retryable, outcome="not_dispatched",
        ) from None
    if not models:
        return None
    names = (controller.model, f"{controller.model}:local")
    if len(models) == 1:
        record = models[0]
        identifiers = [value for key in ("name", "model") if (value := record.get(key)) is not None]
        if identifiers and all(value in names for value in identifiers):
            return record
    raise WorkloadBusy("Wait for the other loaded Ollama model to unload.", outcome="not_dispatched")


def _lease(record):
    if record is None:
        return None
    digest, context, expires = (record.get(field) for field in ("digest", "context_length", "expires_at"))
    if (
        isinstance(digest, str) and digest
        and type(context) is int and context > 0
        and isinstance(expires, str) and expires
    ):
        return digest, context, expires
    return None


class _ManagedModel:
    def __init__(self, client, controller, *, defer_residency):
        self._client = client
        self._controller = controller
        self._may_unload = None if defer_residency else _running_model(controller) is None
        self._lease = None

    def __getattr__(self, name):
        return getattr(self._client, name)

    def generate(self, *args, **kwargs):
        try:
            before = _running_model(self._controller)
            if self._may_unload is None:
                self._may_unload = before is None
            elif before is not None and (self._lease is None or _lease(before) != self._lease):
                self._may_unload = False
            result = self._client.generate(*args, **kwargs)
        except BaseException:
            # A cancelled or failed request may still be active on the server.
            self._may_unload = False
            raise

        if self._may_unload:
            try:
                observed = _lease(_running_model(self._controller))
            except ProviderError:
                self._may_unload = False
            else:
                self._may_unload = observed is not None and (
                    before is None or observed[:2] == self._lease[:2]
                )
                self._lease = observed
        return result

    def unload_if_owned(self):
        if not self._may_unload or self._lease is None:
            return
        try:
            if _lease(_running_model(self._controller)) != self._lease:
                return
            self._controller.unload()
            if _running_model(self._controller) is not None:
                log.warning("Ollama still lists the session model after unload.")
        except ProviderError:
            log.warning("Could not verify the Ollama session model was unloaded.")


@contextmanager
def local_model_session(client, *, controller=None, defer_residency=False):
    """Yield a scheduled provider for the synchronous work inside a locked session.

    The control client needs a short timeout and independent cancellation state.
    Ollama exposes residency snapshots, so lease checks coordinate Council
    callers and cannot certify ownership against unrelated Ollama clients.
    """
    if controller is None and not isinstance(client, Ollama):
        yield client
        return
    if controller is None:
        controller = type(client)(client.model, timeout=5)
    if controller.model != client.model or not client.model:
        raise ValueError("The Ollama generation and control models must match.")
    managed = _ManagedModel(client, controller, defer_residency=defer_residency)
    yield managed
    managed.unload_if_owned()
