# Codex History

A scrollable activity timeline for the active Codex CLI session.

Review recent activity without searching through command output. History keeps the current conversation in view.

History now counts visible events and uses distinct markers for tool calls, questions, reviews and errors. The timeline stays still while you read.

```text
History                       7 events
< All >  Filter ──────────────────────
10:00:08  ◆ Turn completed
10:00:07  ● Final answer
10:00:05  › Files changed
10:00:04  › File change
10:00:03  › Command
10:00:01  ◆ Turn started
10:00:00  ● User message
Up/Down Scroll  Esc Codex

History                       2 events
< Turns >  Filter ────────────────────
10:00:08  ◆ Turn completed
10:00:01  ◆ Turn started
Up/Down Scroll  Esc Codex
```

## Install the terminal tool

Use Python 3.11 or later, modern tmux and a signed-in Codex CLI on macOS or Linux. Install with [pipx](https://pipx.pypa.io/) from the tagged source.

```sh
pipx install git+https://github.com/Aragorn2046/codex-history.git@v0.3.0
codex-history --demo
codex-history
```

The offline demo uses fictional data. To resume an existing conversation, run `codex-history resume`. Use one companion at a time.

F6 focuses history, F9 toggles the sidebar and Esc returns to Codex.

## Optional Codex skill

This companion skill works inside chat. Start the terminal command above for the live interface.

```sh
codex plugin marketplace add Aragorn2046/codex-flightdeck
codex plugin add codex-history@codex-terminal-tools
```

In a new conversation, try `$session-timeline`. Build a chronological activity timeline from the current conversation when the user asks for Codex History.

## Privacy and compatibility

The panel reads local data for the current thread. Anyone who can see your screen may see conversation content. Your normal Codex account settings still apply. The tool adds no telemetry. Session records and terminal behavior can change between Codex releases. Some information appears only after the first turn.

Launch `codex` directly for the standard interface. Run `pipx uninstall codex-history` to remove the terminal command.

## Run from source

```sh
git clone https://github.com/Aragorn2046/codex-history.git
cd codex-history
python3 -m unittest discover -s tests
python3 -m codex_history --demo
```

## Related projects

- [Codex Flightdeck](https://github.com/Aragorn2046/codex-flightdeck)
- [Codex My Answers](https://github.com/Aragorn2046/codex-my-answers)
- [Codex My Tasks](https://github.com/Aragorn2046/codex-my-tasks)
- [Codex Usage Deck](https://github.com/Aragorn2046/codex-usage-deck)
- [Codex Tabs](https://github.com/Aragorn2046/codex-tabs)
- [Codex History](https://github.com/Aragorn2046/codex-history)

Independent community software for Codex CLI. MIT licensed. See [LICENSE](LICENSE).
