import { type CommandClient, type CommandResult, createCommand } from "@pifire/core/command";
import type { DashSocketPayload } from "@pifire/core/contracts/core";
import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { TimerBar } from "../../../../src/components/shell/TimerBar";
import { TimerModal } from "../../../../src/components/shell/TimerModal";

const OK: CommandResult = { ok: true, message: "" };

type Timer = DashSocketPayload["timer"];

const timer = (over: Partial<Timer> = {}): Timer => ({
  timerId: null,
  state: "stopped",
  remainingS: 0,
  current: false,
  startedWallS: null,
  projectedEndWallS: null,
  keepWarm: false,
  shutdown: false,
  ...over,
});

/** A command stub that records the order in which timer commands were issued. */
function stubCommand() {
  const calls: string[] = [];
  const record =
    (name: string) =>
    async (...args: unknown[]) => {
      calls.push(args.length ? `${name}:${String(args[0])}` : name);
      return OK;
    };
  const command: CommandClient = {
    setMode: rs.fn(async () => OK),
    hold: rs.fn(async () => OK),
    setSmokePlus: rs.fn(async () => OK),
    setSear: rs.fn(async () => OK),
    setPMode: rs.fn(async () => OK),
    prime: rs.fn(async () => OK),
    timerStart: rs.fn(record("start")),
    timerStartWithOptions: rs.fn(
      async (seconds: number, options: { shutdown: boolean; keepWarm: boolean }) => {
        calls.push(`start:${seconds}:shutdown=${options.shutdown}:keep_warm=${options.keepWarm}`);
        return OK;
      },
    ),
    timerPause: rs.fn(record("pause")),
    timerStop: rs.fn(record("stop")),
    timerShutdown: rs.fn(record("shutdown")),
    timerKeepWarm: rs.fn(record("keep_warm")),
    system: rs.fn(async () => OK),
    setUnits: rs.fn(async () => OK),
    manualOutput: rs.fn(async () => OK),
    manualPwm: rs.fn(async () => OK),
    recipeNextStep: rs.fn(async () => OK),
    recipeUnpause: rs.fn(async () => OK),
  };
  return { command, calls };
}

function open(over: Partial<Timer> = {}) {
  const { command, calls } = stubCommand();
  const onClose = rs.fn();
  render(<TimerModal timer={timer(over)} command={command} onClose={onClose} />);
  return { command, calls, onClose };
}

const hours = () => screen.getByLabelText("Hours") as HTMLInputElement;
const minutes = () => screen.getByLabelText("Minutes") as HTMLInputElement;
const startButton = () => screen.getByRole("button", { name: "Start" });

describe("TimerModal", () => {
  it("renders as a dialog with both sliders at zero", () => {
    open();
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(hours().value).toBe("0");
    expect(minutes().value).toBe("0");
  });

  it("bounds the sliders to the ranges base.html uses", () => {
    open();
    expect(hours().min).toBe("0");
    expect(hours().max).toBe("23");
    expect(minutes().min).toBe("0");
    expect(minutes().max).toBe("59");
  });

  it("shows the slider values as they move", () => {
    open();
    fireEvent.change(hours(), { target: { value: "2" } });
    fireEvent.change(minutes(), { target: { value: "30" } });
    expect(hours().value).toBe("2");
    expect(minutes().value).toBe("30");
    expect(screen.getByText("2")).toBeTruthy();
    expect(screen.getByText("30")).toBeTruthy();
  });

  // The flags travel WITH the start rather than as their own requests -- see
  // the cross-process pin at the bottom of this file for why that shape is
  // kept now that a split write would no longer lose them.
  it("sends the expiry flags WITH the start, in a single command", async () => {
    const { command, calls, onClose } = open();
    fireEvent.change(hours(), { target: { value: "1" } });
    fireEvent.change(minutes(), { target: { value: "30" } });
    fireEvent.click(screen.getByLabelText("Shutdown Grill"));

    await fireEvent.click(startButton());
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();

    expect(calls).toEqual(["start:5400:shutdown=true:keep_warm=false"]);
    expect(command.timerStartWithOptions).toHaveBeenCalledWith(90 * 60, {
      shutdown: true,
      keepWarm: false,
    });
    expect(command.timerShutdown).not.toHaveBeenCalled();
    expect(command.timerKeepWarm).not.toHaveBeenCalled();
    expect(command.timerStart).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
  });

  it("converts hours and minutes to seconds", async () => {
    const { command } = open();
    fireEvent.change(minutes(), { target: { value: "1" } });
    await fireEvent.click(startButton());
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(command.timerStartWithOptions).toHaveBeenCalledWith(60, {
      shutdown: false,
      keepWarm: false,
    });
  });

  it("sends keep_warm true when the box is checked", async () => {
    const { calls } = open();
    fireEvent.change(minutes(), { target: { value: "5" } });
    fireEvent.click(screen.getByLabelText("Start Keep Warm"));
    await fireEvent.click(startButton());
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(calls).toEqual(["start:300:shutdown=false:keep_warm=true"]);
  });

  it("seeds the choice from the flag already set on the control process", () => {
    open({ shutdown: false, keepWarm: true });
    expect((screen.getByLabelText("Start Keep Warm") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("Shutdown Grill") as HTMLInputElement).checked).toBe(false);
    expect((screen.getByLabelText("Nothing") as HTMLInputElement).checked).toBe(false);
  });

  it("resolves a control process carrying BOTH flags to shutdown, as the backend does", () => {
    // notify/notifications.py:141-159 is `if shutdown: ... elif keep_warm: ...`,
    // so shutdown wins and keep-warm never runs. Showing both as selected would
    // promise an outcome the grill will not deliver.
    open({ shutdown: true, keepWarm: true });
    expect((screen.getByLabelText("Shutdown Grill") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("Start Keep Warm") as HTMLInputElement).checked).toBe(false);
  });

  it("cannot arm shutdown and keep warm together", async () => {
    // The whole point of the single choice: picking one clears the other, so no
    // gesture can produce the both-armed state the backend silently collapses.
    const { calls } = open();
    fireEvent.change(minutes(), { target: { value: "5" } });
    fireEvent.click(screen.getByLabelText("Shutdown Grill"));
    fireEvent.click(screen.getByLabelText("Start Keep Warm"));
    await fireEvent.click(startButton());
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    expect(calls).toEqual(["start:300:shutdown=false:keep_warm=true"]);
  });

  // A 0h0m submission must never reach the backend: /api/set/timer/start/0
  // parses as a float, so the backend would happily arm a 0-second timer, and
  // a missing/non-numeric segment silently becomes 60 seconds. Either way the
  // user gets a timer they did not ask for.
  it("refuses a 0h0m submission instead of sending it", async () => {
    const { command, calls, onClose } = open();
    await fireEvent.click(startButton());
    await Promise.resolve();

    expect(calls).toEqual([]);
    expect(command.timerStartWithOptions).not.toHaveBeenCalled();
    expect(command.timerStart).not.toHaveBeenCalled();
    expect(command.timerShutdown).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("alert").textContent).toMatch(/longer than zero|at least/i);
  });

  it("clears the zero-duration complaint once a real duration is chosen", async () => {
    open();
    await fireEvent.click(startButton());
    await Promise.resolve();
    expect(screen.queryByRole("alert")).toBeTruthy();

    fireEvent.change(minutes(), { target: { value: "1" } });

    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("cancels without issuing any command", () => {
    const { calls, onClose } = open();
    fireEvent.change(minutes(), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(calls).toEqual([]);
    expect(onClose).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// Cross-process pin: what actually reaches the control process.
//
// The single request is /api/set/timer/start/{seconds}/{options}, which queues
// exactly one named timer operation on the server. Splitting it into a start
// plus two flag writes used to lose the flags under the retired whole-snapshot
// queue model. Writers now state what they changed (common/control_delta.py), so
// a split write would survive.
//
// The duration is accepted against the controller's current monotonic domain;
// neither browser epochs nor projected wall end labels establish deadlines.
//
// So "how many requests did this submission produce" is still the property
// worth pinning: one gesture, one request, one write, no client-computed clock.
// ---------------------------------------------------------------------------
describe("TimerModal over the real command client", () => {
  let requests: { url: string; init: RequestInit | undefined }[];

  beforeEach(() => {
    requests = [];
    rs.stubGlobal(
      "fetch",
      rs.fn(async (url: string, init?: RequestInit) => {
        requests.push({ url, init });
        return {
          ok: true,
          headers: new Headers(),
          json: async () => ({ result: "OK", message: "Command was accepted successfully." }),
        };
      }),
    );
  });
  afterEach(() => {
    rs.unstubAllGlobals();
  });

  function start(over: Partial<Timer>, h: number, m: number, flags: string[]) {
    const onClose = rs.fn();
    render(<TimerModal timer={timer(over)} command={createCommand("")} onClose={onClose} />);
    fireEvent.change(hours(), { target: { value: String(h) } });
    fireEvent.change(minutes(), { target: { value: String(m) } });
    for (const flag of flags) fireEvent.click(screen.getByLabelText(flag));
    fireEvent.click(startButton());
    return onClose;
  }

  it("sends the expiry choice and the countdown as ONE request", async () => {
    const onClose = start({}, 1, 30, ["Shutdown Grill"]);
    await waitFor(() => {
      expect(onClose).toHaveBeenCalled();
    });

    // One request, not three: one gesture, one write, and an end the server
    // computed from its own clock.
    expect(requests).toHaveLength(1);
    expect(requests[0].url).toBe("/api/set/timer/start/5400/shutdown");
    expect(requests[0].init?.method).toBe("POST");
  });

  it("names only the flags that are ticked", async () => {
    const onClose = start({}, 0, 5, ["Start Keep Warm"]);
    await waitFor(() => {
      expect(onClose).toHaveBeenCalled();
    });
    expect(requests).toHaveLength(1);
    expect(requests[0].url).toBe("/api/set/timer/start/300/keep_warm");
  });

  it("says so explicitly when neither flag is ticked", async () => {
    const onClose = start({}, 0, 5, []);
    await waitFor(() => {
      expect(onClose).toHaveBeenCalled();
    });
    // 'none' rather than an empty segment: an empty path segment collapses the
    // URL to the 3-argument form, which leaves both flags at whatever a
    // previous cook left behind.
    expect(requests[0].url).toBe("/api/set/timer/start/300/none");
  });

  // The whole point of the server-side form: the request contains a duration
  // and nothing that came off the browser clock.
  it("sends a duration, never a timestamp", async () => {
    const onClose = start({}, 2, 0, []);
    await waitFor(() => {
      expect(onClose).toHaveBeenCalled();
    });
    expect(requests[0].url).toBe("/api/set/timer/start/7200/none");
    expect(requests[0].init?.body).toBeUndefined();
    const nowSeconds = String(Math.floor(Date.now() / 1000)).slice(0, 6);
    expect(requests[0].url).not.toContain(nowSeconds);
  });

  it("still refuses 0h0m without issuing any request", async () => {
    const onClose = start({}, 0, 0, []);
    await waitFor(() => {
      expect(screen.getByRole("alert")).toBeTruthy();
    });
    expect(requests).toEqual([]);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps a rejected start visible with its inputs and permits a successful retry", async () => {
    let accept = false;
    rs.stubGlobal(
      "fetch",
      rs.fn(async (url: string) => {
        requests.push({ url, init: undefined });
        return {
          ok: true,
          headers: new Headers(),
          json: async () => ({
            result: accept ? "OK" : "ERROR",
            message: accept ? "" : "Timer cannot start while paused",
          }),
        };
      }),
    );
    render(<TimerBar timer={timer()} command={createCommand("")} />);
    fireEvent.click(screen.getByRole("button", { name: "Start timer" }));
    fireEvent.change(hours(), { target: { value: "1" } });
    fireEvent.change(minutes(), { target: { value: "15" } });
    fireEvent.click(screen.getByLabelText("Start Keep Warm"));
    fireEvent.click(startButton());

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Timer cannot start while paused"),
    );
    expect(screen.getByRole("dialog", { name: "Set Timer" })).toBeInTheDocument();
    expect(hours().value).toBe("1");
    expect(minutes().value).toBe("15");
    expect(screen.getByLabelText("Start Keep Warm")).toBeChecked();
    expect(startButton()).not.toBeDisabled();

    accept = true;
    fireEvent.click(startButton());
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(requests.map(({ url }) => url)).toEqual([
      "/api/set/timer/start/4500/keep_warm",
      "/api/set/timer/start/4500/keep_warm",
    ]);
  });

  it("allows only one pending start and closes only after acceptance", async () => {
    let resolve!: (value: Response) => void;
    rs.stubGlobal(
      "fetch",
      rs.fn((url: string) => {
        requests.push({ url, init: undefined });
        return new Promise<Response>((done) => {
          resolve = done;
        });
      }),
    );
    render(<TimerBar timer={timer()} command={createCommand("")} />);
    fireEvent.click(screen.getByRole("button", { name: "Start timer" }));
    fireEvent.change(minutes(), { target: { value: "5" } });
    const submit = startButton();
    fireEvent.click(submit);
    fireEvent.click(submit);
    expect(submit).toBeDisabled();
    expect(screen.getByRole("dialog", { name: "Set Timer" })).toBeInTheDocument();
    expect(requests).toHaveLength(1);

    resolve(
      new Response(JSON.stringify({ result: "OK", message: "" }), {
        headers: { "Content-Type": "application/json" },
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });
});
