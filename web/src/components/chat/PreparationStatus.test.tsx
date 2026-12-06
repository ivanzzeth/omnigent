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
  ["invalid-json", "Waiting for preparation"],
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
  render(
    <PreparationStatus
      labels={{
        lingxiao_preparation: "{}",
        ...(result ? { lingxiao_preparation_result: result } : {}),
      }}
    />,
  );
  expect(screen.getByRole("status")).toHaveTextContent(expected);
  expect(screen.getByText(/Source availability/)).toBeInTheDocument();
});
