---
name: command-execution
description: Discover a real command and execute exactly the current member's explicit request.
allowed-tools:
  - call_plugin
  - list_capabilities
---

Query list_capabilities to discover the currently registered command name, native parser usage, purpose and model authorization. Do not run a command to discover its behavior or probe permissions. A displayed whitelist entry is not a permission grant: native filters and handler checks run with the actual current Session identity.

Use call_plugin only when this member explicitly requests command execution. Pass the original command and necessary arguments, optionally including one configured Entari prefix. The runtime normalizes a legal prefix once. Do not strip an arbitrary slash or dot, invent a command, broaden its arguments, chain calls, or retry a denied command. A replaced or unloaded declaration requires a new turn; it is not permission to call the replacement.

Workshop candidates are not live commands. Activation, acceptance and model authorization are separate states; activation cannot extend the configured whitelist. Ambient participation, scheduled tasks and autonomous contact cannot call arbitrary plugin commands.
