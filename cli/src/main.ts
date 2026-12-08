import { bind, type Command, flagList, GLOBAL, listed, parseFor, select, synopsis } from "./commands/command.js";
// DALTON-HOOK(drive-kill-switch): filter CLI commands using availableCommands(env).
import { availableCommands } from "./commands/index.js";
import { resolveCredential } from "./credentials.js";
import { CliError, Exit } from "./errors.js";
import { commandHelp, commandLines } from "./help.js";
import { Api, VERSION } from "./http.js";
import { printable } from "./output.js";
import { CLI_NAME } from "./name.js";

// DALTON-HOOK(drive-kill-switch): format help from the filtered availableCommands list.
function help(commands: readonly Command[]): string {
  // One-word commands (login, logout, whoami) stand together.
  const group = (c: Command) => (c.words.length > 1 ? c.words[0] : "");
  const shown = listed(commands);
  const groups = [...new Set(shown.map(group))].map((g) => commandLines(shown.filter((c) => group(c) === g)));
  return `langalpha ${VERSION}: LangAlpha from the command line

Usage: ${CLI_NAME} <command> [options]          ${CLI_NAME} <command> --help shows its options
       la is the short name, where your shell does not alias it to ls

${groups.join("\n\n")}

  WS is a workspace id, its exact name, or "home".

Options:
${flagList(GLOBAL)}

Exit codes: 0 ok, 1 error, 2 usage, 3 not signed in, not allowed, or declined in the app,
            4 not found, 5 conflict, 6 the turn is waiting for approval,
            7 the turn failed or was cancelled.
`;
}
/** No command matched: help when asked or when a group's commands are wanted. */
function unmatched(commands: readonly Command[], words: readonly string[], asked: boolean): number {
  if (words.length === 0 || words[0] === "help") {
    process.stdout.write(help(commands));
    return words.length || asked ? Exit.ok : Exit.usage;
  }
  const group = listed(commands).filter((c) => c.words[0] === words[0]);
  asked ||= words.includes("--help") || words.includes("-h");
  if (group.length && (words.length === 1 || words[1]!.startsWith("-"))) {
    (asked ? process.stdout : process.stderr).write(`${commandLines(group)}\n`);
    return asked ? Exit.ok : Exit.usage;
  }
  const named = words.slice(0, group.length ? 2 : 1).join(" ");
  process.stderr.write(`Unknown command: ${printable(named)}\n\n${group.length ? `${commandLines(group)}\n` : help(commands)}`);
  return Exit.usage;
}

export async function main(argv: string[], env: NodeJS.ProcessEnv = process.env): Promise<number> {
  let json = argv.includes("--json");
  let command: Command | undefined;
  try {
    const commands = availableCommands(env);
    const selection = select(commands, argv);
    command = selection.command;
    const parsed = parseFor(command, selection.rest);
    const { values } = parsed;
    json = values.has("json");
    if (values.has("version")) {
      process.stdout.write(`${VERSION}\n`);
      return Exit.ok;
    }
    if (!command) return unmatched(commands, selection.words, values.has("help"));
    if (values.has("help")) {
      process.stdout.write(commandHelp(command));
      return Exit.ok;
    }
    const args = bind(command, parsed);
    const api = new Api(resolveCredential({ server: args.str("server"), token: args.str("token") }));
    return (await command.run({ api, args, json, argv: selection.passed })) ?? Exit.ok;
  } catch (e) {
    const err = e instanceof CliError ? e : new CliError(e instanceof Error ? e.message : String(e));
    if (json) {
      process.stderr.write(`${JSON.stringify({ error: err.message, status: err.status, detail: err.detail })}\n`);
    } else {
      // A usage error of our own, not a server's 400 or 422, shows how the command goes.
      const how = command && err.code === Exit.usage && err.status === undefined ? `\nUsage: ${CLI_NAME} ${synopsis(command)}` : "";
      process.stderr.write(`${CLI_NAME}: ${printable(err.message)}${how}\n`);
    }
    return err.code;
  }
}

main(process.argv.slice(2)).then(
  (code) => {
    process.exitCode = code;
  },
  (e) => {
    process.stderr.write(`${CLI_NAME}: ${printable(e instanceof Error ? e.message : String(e))}\n`);
    process.exitCode = Exit.error;
  },
);
