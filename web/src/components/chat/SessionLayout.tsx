import type { ReactNode } from "react";
import { PreparationStatus } from "./PreparationStatus";

/** Keep terminal overlays scoped to the chat surface, below preparation. */
export function SessionLayout({
  mainAgent,
  binding,
  result,
}: {
  mainAgent: ReactNode;
  binding?: Record<string, unknown> | null;
  result?: Record<string, unknown> | null;
}) {
  const hasPreparation = !!(binding || result);
  return (
    <div
      className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden [--preparation-header-height:3.5rem] md:[--preparation-header-height:3rem]"
      style={
        hasPreparation
          ? {
              paddingTop:
                "calc(var(--preparation-header-height) + max(0px, calc(var(--omnigent-safe-top, 0px) - 0.5rem)))",
            }
          : undefined
      }
    >
      <PreparationStatus binding={binding} result={result} />
      <div data-chat-surface className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        {mainAgent}
      </div>
    </div>
  );
}
