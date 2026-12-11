# Example task

Task: Create hello.txt, list the workspace, and verify its contents.

Run it offline with the mock provider:

```
./styx demo --workspace ./workspace --data-dir ./data
```

The mock provider runs a fixed, safe script: it writes hello.txt,
lists the workspace, reads hello.txt, and finishes. It makes no model
call and no network call.

For a real model through a 9Router-style OpenAI-compatible endpoint:

```
STYX_API_KEY=your-key-here ./styx run \
  --task "List the workspace" \
  --workspace ./workspace \
  --provider openai_compatible \
  --base-url http://127.0.0.1:20128/v1 \
  --model darren1
```

Replace the key with your own, never commit it, and expect the model
to return one JSON action at a time, as documented in README.md.
