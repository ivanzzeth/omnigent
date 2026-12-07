import { cleanup, render, screen, fireEvent } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { SessionLayout } from "./SessionLayout";
import { PreparationStatus } from "./PreparationStatus";

afterEach(cleanup);

it("does not claim readiness for the unchanged legacy path", () => {
  const { container } = render(<PreparationStatus />);
  expect(container).toBeEmptyDOMElement();
});

it.each([
  [undefined, "Waiting for preparation"],
  [JSON.stringify({ status: "passed" }), "Preparation unsupported"],
  [JSON.stringify({ schema_version: 1, status: "unsupported" }), "Preparation unsupported"],
  [
    JSON.stringify({ schema_version: 1, status: "failed", reason: "permission_denied" }),
    "Preparation failed",
  ],
  [
    JSON.stringify({
      schema_version: 1,
      status: "passed",
      validation_status: "passed",
      workspace: "/task/reviewer",
      native_permissions: { observed: "unknown" },
    }),
    "Validation ready",
  ],
])("renders the original observation %s", (result, expected) => {
  render(<PreparationStatus binding={{}} result={result ? JSON.parse(result) : undefined} />);
  expect(screen.getByRole("status")).toHaveTextContent(expected);
  fireEvent.click(screen.getByRole("button"));
  expect(screen.getByText(/Source availability/)).toBeInTheDocument();
});

it.each(["failed", "passed", "unknown"])("shows revoked %s observations as history", (status) => {
  const result = {
    schema_version: 1,
    status,
    validation_status: "passed",
    run_id: "original-run",
    phase: "check",
    reason: "original observation",
    native_permissions: { expected: "full", observed: "unknown" },
  };
  const { rerender } = render(<PreparationStatus binding={null} result={result} />);
  expect(screen.getByRole("status")).toHaveTextContent("Historical preparation observation");
  expect(screen.getByRole("status")).toHaveTextContent("not current READY");
  if (status !== "passed")
    expect(screen.getByRole("status")).not.toHaveTextContent("Validation ready");
  fireEvent.click(screen.getByRole("button"));
  expect(screen.getByText("original-run")).toBeInTheDocument();
  expect(screen.getAllByText("unknown").length).toBeGreaterThan(0);
  rerender(<PreparationStatus binding={{ generation: 2 }} result={null} />);
  expect(screen.getByRole("status")).toHaveTextContent("Waiting for preparation");
  expect(screen.queryByText(/original-run/)).not.toBeInTheDocument();
});

it("keeps bounded details below the header and outside the terminal/composer surface", async () => {
  const user = userEvent.setup();
  const path = "/task/" + "long-path".repeat(200);
  const result = {
    schema_version: 1,
    status: "failed",
    phase: "writable_cache",
    reason: "permission_denied",
    next_step: "Repair cache",
    workspace: path,
    components: [{ name: "web", commands: [{ invocation: "check-validation", exit_code: 1 }] }],
  };
  const { container, rerender } = render(
    <SessionLayout result={result} mainAgent={<textarea aria-label="Composer" />} />,
  );
  const layout = container.firstElementChild as HTMLElement;
  expect(layout.style.paddingTop).toContain("--preparation-header-height");
  expect(layout.className).toContain("md:[--preparation-header-height:3rem]");
  const surface = container.querySelector("[data-chat-surface]")!;
  expect(surface).toContainElement(screen.getByRole("textbox"));
  expect(surface).not.toContainElement(screen.getByRole("button"));
  const button = screen.getByRole("button");
  expect(button).toHaveAttribute("aria-expanded", "false");
  await user.click(button);
  expect(button).toHaveAttribute("aria-expanded", "true");
  const details = screen.getByText("permission_denied").closest("dl")!.parentElement!;
  expect(details.className).toContain("max-h-[30vh]");
  expect(details.className).toContain("overflow-y-auto");
  expect(screen.getByText(path)).toHaveClass("min-w-0");
  expect(screen.getByText(/Command: check-validation/)).toHaveTextContent("exit 1");
  expect(screen.getByText("Full observation JSON").parentElement).not.toHaveAttribute("open");
  await user.keyboard("{Enter}");
  expect(button).toHaveAttribute("aria-expanded", "false");
  await user.keyboard(" ");
  expect(button).toHaveAttribute("aria-expanded", "true");
  await user.type(screen.getByRole("textbox"), "still usable");
  expect(screen.getByRole("textbox")).toHaveValue("still usable");
  rerender(<SessionLayout mainAgent={<textarea aria-label="Composer" />} />);
  expect(layout.style.paddingTop).toBe("");
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});
