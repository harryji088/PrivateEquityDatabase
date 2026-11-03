const test = require("node:test");
const assert = require("node:assert/strict");
const metrics = require("../dashboard_metrics.js");

test("uses geometric interval excess and drawdown", () => {
  const result = metrics.calculate(
    [1, 1.1], [0.2, 0.1], [0.1], "2026-01-01", "2026-01-08",
  );
  assert.ok(Math.abs(result.excessReturn - (1.1 / 1.2 - 1)) < 1e-12);
  assert.deepEqual(
    metrics.excessDrawdownSeries([0.2, 0.1], ["2026-01-01", "2026-01-08"]),
    [["01-01", 0], ["01-08", (1.1 / 1.2 - 1) * 100]],
  );
});

test("single-point ranges and insufficient volatility are unavailable", () => {
  const result = metrics.calculate([1.05], [0.02], [], "2026-01-08", "2026-01-08");
  assert.equal(result.totalReturn, null);
  assert.equal(result.annualizedReturn, null);
  assert.equal(result.excessReturn, null);
  assert.equal(result.annualizedVolatility, null);
  assert.equal(result.sharpe, null);
  assert.equal(result.winRate, null);
  assert.equal(result.weekCount, 0);
  assert.equal(result.maxDrawdown, null);
});

test("zero drawdown is an observation and synthetic anchors are not weeks", () => {
  assert.deepEqual(
    metrics.latestObservation([-0.05, 0, null], ["2026-01-09", "2026-01-16", "2026-01-23"]),
    {value: 0, date: "2026-01-16", index: 1},
  );
  assert.equal(metrics.realObservationCount(
    [1, 1.05, null, 1.08], ["BASELINE-2026", "0105-0109", "0112-0116", "0119-0123"],
  ), 2);
  assert.equal(metrics.latestObservation([null], ["2026-01-09"]), null);
});

test("missing excess endpoints cannot silently shorten a selected return interval", () => {
  const result = metrics.calculate(
    [1, 1.1, 1.2], [null, 0.02, 0.03], [0.1, 0.09], "2026-01-01", "2026-01-15",
  );
  assert.equal(result.excessReturn, null);
  assert.ok(Math.abs(result.totalReturn - 0.2) < 1e-12);
});

test("drawdown charts retain missing weeks as breaks", () => {
  assert.deepEqual(
    metrics.excessDrawdownSeries([0.1, null, 0.045], ["2026-01-09", "2026-01-16", "2026-01-23"]),
    [["01-09", 0], ["01-16", null], ["01-23", (1.045 / 1.1 - 1) * 100]],
  );
});

test("ignores null and non-finite weekly returns", () => {
  const result = metrics.calculate(
    [1, 1.01, 1.03], [0, 0.005, 0.01], [null, 0.01, Number.NaN, -0.005],
    "2026-01-01", "2026-01-15",
  );
  assert.equal(result.weekCount, 2);
  assert.equal(result.winRate, 0.5);
  assert.ok(result.annualizedVolatility > 0);
});
