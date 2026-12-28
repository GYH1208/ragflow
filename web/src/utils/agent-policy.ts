// Navigation mirrors the host policy. The API also enforces it on every request.
declare const __RAGFLOW_AGENTS_DISABLED__: boolean;

export const agentsDisabled =
  typeof __RAGFLOW_AGENTS_DISABLED__ !== 'undefined' &&
  __RAGFLOW_AGENTS_DISABLED__;
