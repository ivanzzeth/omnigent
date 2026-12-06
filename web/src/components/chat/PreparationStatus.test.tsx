import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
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
  expect(screen.getByText(/Source availability/)).toBeInTheDocument();
});

it.each(["failed", "passed"])("shows revoked %s observations as history", (status) => {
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
  expect(screen.getByRole("status")).not.toHaveTextContent("Validation ready");
  expect(screen.getByText(/original-run/)).toHaveTextContent('"observed": "unknown"');
  rerender(<PreparationStatus binding={{ generation: 2 }} result={null} />);
  expect(screen.getByRole("status")).toHaveTextContent("Waiting for preparation");
  expect(screen.queryByText(/original-run/)).not.toBeInTheDocument();
});
