import type { ReactNode } from "react";

export type IconName =
  | "arrow"
  | "history"
  | "lab"
  | "logout"
  | "play"
  | "plus"
  | "reset"
  | "shield"
  | "stop"
  | "terminal";

const paths: Record<IconName, ReactNode> = {
  arrow: <path d="M5 12h14M13 6l6 6-6 6" />,
  history: (
    <>
      <path d="M3 12a9 9 0 1 0 3-6.7L3 8" />
      <path d="M3 3v5h5m4-1v5l3 2" />
    </>
  ),
  lab: (
    <>
      <path d="M9 3h6m-5 0v6l-5 9a2 2 0 0 0 1.7 3h10.6a2 2 0 0 0 1.7-3l-5-9V3" />
      <path d="M7.5 16h9" />
    </>
  ),
  logout: <path d="M10 5H5v14h5M14 8l4 4-4 4m4-4H9" />,
  play: <path d="m8 5 11 7-11 7V5Z" />,
  plus: <path d="M12 5v14M5 12h14" />,
  reset: (
    <>
      <path d="M4 7h5V2" />
      <path d="M5.6 17.5A9 9 0 1 0 4 7" />
    </>
  ),
  shield: (
    <>
      <path d="M12 3 4.5 6v5.5c0 4.6 3.2 7.9 7.5 9.5 4.3-1.6 7.5-4.9 7.5-9.5V6L12 3Z" />
      <path d="m9 12 2 2 4-4" />
    </>
  ),
  stop: <rect x="6" y="6" width="12" height="12" rx="1" />,
  terminal: <path d="m5 7 4 4-4 4M11 16h7" />,
};

export default function Icon({ name, size = 16 }: { name: IconName; size?: number }) {
  return (
    <svg
      aria-hidden="true"
      width={`${size / 16}rem`}
      height={`${size / 16}rem`}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      {paths[name]}
    </svg>
  );
}
