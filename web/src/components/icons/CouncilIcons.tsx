import type { SVGProps } from "react";

export interface IconProps extends SVGProps<SVGSVGElement> {
  size?: number;
}

const baseProps = (size: number): SVGProps<SVGSVGElement> => ({
  width: size,
  height: size,
  viewBox: "0 0 20 20",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.5,
  strokeLinecap: "round",
  strokeLinejoin: "round",
  "aria-hidden": true,
});

/** Brand mark for the global header (adapts to Light & Dark mode via currentColor + --accent) */
export function CouncilLogo({ size = 24, ...props }: IconProps) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      {...props}
    >
      <rect
        x="1"
        y="1"
        width="30"
        height="30"
        rx="6"
        stroke="currentColor"
        strokeOpacity="0.22"
        strokeWidth="1.5"
      />
      <path
        d="M16 7.5L23.36 20.25H8.64L16 7.5Z"
        stroke="currentColor"
        strokeOpacity="0.28"
        strokeWidth="1.35"
        strokeLinejoin="round"
      />
      <path
        d="M16 7.5V16M23.36 20.25L16 16M8.64 20.25L16 16"
        stroke="currentColor"
        strokeOpacity="0.8"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
      <circle cx="16" cy="7.5" r="2.1" fill="currentColor" />
      <circle cx="23.36" cy="20.25" r="2.1" fill="currentColor" />
      <circle cx="8.64" cy="20.25" r="2.1" fill="currentColor" />
      <circle cx="16" cy="16" r="2.9" fill="var(--accent, #C2410C)" />
    </svg>
  );
}

/** Workspace (3-pane deliberation workbench) */
export function IconWorkspace({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
      <path d="M7 3.5V16.5M13.5 3.5V16.5" />
    </svg>
  );
}

/** Dashboard (summary grid) */
export function IconDashboard({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="3" y="3" width="6" height="6" rx="1.2" />
      <rect x="11" y="3" width="6" height="4" rx="1.2" />
      <rect x="11" y="9" width="6" height="8" rx="1.2" />
      <rect x="3" y="11" width="6" height="6" rx="1.2" />
    </svg>
  );
}

/** Project Context (immutable snapshot layers) */
export function IconContext({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M10 3L17 6.8L10 10.6L3 6.8L10 3Z" />
      <path d="M3 10.2L10 14L17 10.2" />
      <path d="M3 13.5L10 17.3L17 13.5" />
    </svg>
  );
}

/** Models (local inference cube) */
export function IconModels({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M10 2.8L16.5 6.4V13.6L10 17.2L3.5 13.6V6.4L10 2.8Z" />
      <path d="M10 10V17.2M10 10L16.5 6.4M10 10L3.5 6.4" />
    </svg>
  );
}

/** Agents (multi-role council nodes) */
export function IconAgents({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <circle cx="10" cy="5.5" r="2.2" />
      <circle cx="4.8" cy="14" r="2.2" />
      <circle cx="15.2" cy="14" r="2.2" />
      <path d="M8.6 7.3L6 12.1M11.4 7.3L14 12.1M7 14H13" />
    </svg>
  );
}

/** Workflows (custom DAG editor) */
export function IconWorkflows({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="2.5" y="7.5" width="4.5" height="5" rx="1" />
      <rect x="13" y="3" width="4.5" height="4.5" rx="1" />
      <rect x="13" y="12.5" width="4.5" height="4.5" rx="1" />
      <path d="M7 10H10M10 10V5.25H13M10 10V14.75H13" />
    </svg>
  );
}

/** Benchmarks (blinded A–E comparison) */
export function IconBenchmarks({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M3 16.5H17" />
      <rect x="4.5" y="9.5" width="2.6" height="7" rx="0.6" />
      <rect x="8.7" y="4.5" width="2.6" height="12" rx="0.6" />
      <rect x="12.9" y="7.2" width="2.6" height="9.3" rx="0.6" />
    </svg>
  );
}

/** Diagnostics (security posture & health) */
export function IconDiagnostics({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M10 2.5L16 5V9.8C16 13.5 13.4 16.2 10 17.5C6.6 16.2 4 13.5 4 9.8V5L10 2.5Z" />
      <path d="M6.8 10.2H8.4L9.5 7.8L10.8 12.2L11.8 10.2H13.2" />
    </svg>
  );
}

/** Coverage Inspector (requirements verification) */
export function IconCoverage({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="3.5" y="3" width="13" height="14" rx="2" />
      <path d="M6.8 7.5L8.1 8.8L10.4 6.5" />
      <path d="M12 7.8H14" />
      <path d="M6.8 12.2L8.1 13.5L10.4 11.2" />
      <path d="M12 12.5H14" />
    </svg>
  );
}

/** SHA-256 Evidence (pinned document seal) */
export function IconEvidence({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M5 3H11.5L15 6.5V16C15 16.6 14.6 17 14 17H5C4.4 17 4 16.6 4 16V4C4 3.4 4.4 3 5 3Z" />
      <path d="M11.5 3V6.5H15" />
      <path d="M7 11.5H12M7 14H10.5M8.5 9.5L7.5 14.5M11 9.5L10 14.5" />
    </svg>
  );
}

/** Verbatim Citation Guard */
export function IconCitation({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M5.5 4.5H3.5V15.5H5.5" />
      <path d="M14.5 4.5H16.5V15.5H14.5" />
      <path d="M7.5 8H12.5M7.5 11.8H11" />
    </svg>
  );
}

/** Local-Only Posture Lock */
export function IconLocalLock({ size = 16, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="4.5" y="9" width="11" height="8" rx="1.8" />
      <path d="M7 9V6.5C7 4.8 8.3 3.5 10 3.5C11.7 3.5 13 4.8 13 6.5V9" />
      <circle cx="10" cy="13" r="1" fill="currentColor" stroke="none" />
    </svg>
  );
}

/** Cloud Consent Gate (explicit approval required) */
export function IconCloudGate({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M6.2 14.5H14.2C15.9 14.5 17.2 13.2 17.2 11.6C17.2 10.1 16 8.9 14.5 8.8C14.1 6.3 12 4.5 9.5 4.5C7 4.5 5 6.4 4.7 8.9C3.6 9.3 2.8 10.4 2.8 11.7C2.8 13.2 4.3 14.5 6.2 14.5Z" />
      <path d="M10 9.5V12.5M10 14.5V17" />
    </svg>
  );
}

/** Sidebar toggle */
export function IconSidebar({ size = 18, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
      <path d="M7.5 3.5V16.5" />
    </svg>
  );
}

/** Theme toggle: Light */
export function IconSun({ size = 16, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <circle cx="10" cy="10" r="3.2" />
      <path d="M10 2.5V4.2M10 15.8V17.5M2.5 10H4.2M15.8 10H17.5M4.7 4.7L5.9 5.9M14.1 14.1L15.3 15.3M15.3 4.7L14.1 5.9M5.9 14.1L4.7 15.3" />
    </svg>
  );
}

/** Theme toggle: Dark */
export function IconMoon({ size = 16, ...props }: IconProps) {
  return (
    <svg {...baseProps(size)} {...props}>
      <path d="M15.8 11.6A6 6 0 0 1 8.4 4.2A6.2 6.2 0 1 0 15.8 11.6Z" />
    </svg>
  );
}
