---
name: loop-anything-platform
description: For Loop authors only. An Agent executing an assigned Run task, including a routing decision, should skip this Skill and work directly from its dispatch. Use this guide when the user asks to create, edit, or validate a Loop definition on Loop Anything.
metadata:
  provider: loop-anything-platform
---

# Build a Loop on Loop Anything

Use this guide in the conversation where the user is designing a workflow. The deliverable is a Loop definition and its business materials. During a Run, the platform sends each Agent the handbook, its role instructions, inputs, evidence, output contract and tool signatures. Write the Loop so that this dispatch is sufficient to begin the assigned work.

## Design the Loop

1. Establish the user’s goal, the evidence needed at each decision, and the conditions for continuing, waiting or finishing. Inspect existing Loops, Skills and scripts for work you can reuse. Use the [build guide](references/build.md) and [platform capabilities](references/platform-capabilities.md) to choose the mechanisms.
2. Put the shared goal, constraints and business success criteria in the Loop handbook. Bind each node’s method to that node. Put the procedure for closing the Run, including any reference to it, only in the instructions for the role responsible for closure. Put evidence-based choices about what to do next in the routing policy. Declare fixed transitions as routes. Link conditional material at the point where it becomes relevant. See [instruction ownership and bindings](references/build.md#three-instruction-layers-and-on-demand-reading).
3. Define the inputs, versioned results and output ports that connect the roles. Bind existing commands or submission wrappers where applicable. Keep references portable across execution machines. See [contracts](references/contracts.md) and [authoring fields and assets](references/build-reference.md).

## Build and verify

Use the configured platform client to discover existing definitions, create or edit a draft, and validate it. The authoring CLI accepts `python3 scripts/call.py TOOL --arguments JSON`. Use `read_capabilities` with `{"capability":"authoring"}` for the connected service’s capabilities. See [connection](references/connection.md) for setup.

Verify a representative path, including what the next role actually receives and which tasks or state changes a submission creates. Use [testing](references/testing.md) to choose between definition validation, simulated scenarios and an authorized real execution. Update the [workflow diagram](references/flow-diagram.md) when its nodes or branches change. Use [Loop configuration](references/loop-config.md) to keep recipient-specific settings separate from the portable package.

When the design calls for a specialized mechanism, consult its reference while building the Loop: [decision routes](references/flow-agent.md), [external waits](references/work.md), [child Loops](references/loop-calls.md), [named-agent configuration](references/communication.md), [dispatch and results](references/dispatch.md), [local timers and conditions](references/local-scheduling.md), [notifications](references/notifications.md), or [observations](references/observations.md). Use the [Run reference](references/run.md) to diagnose an authoring test.
