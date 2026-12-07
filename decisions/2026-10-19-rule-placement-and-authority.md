# Rule placement and agent authority (2026-10-19)

## Decision

One owner file per rule. A rule lives where the harness injects it at the latest moment before the decision it governs: a hook refusal text, a skill step, an agent definition. The always-on files (`rules/always-on.md`, `rules/always-on-claude.md`) keep only rules that apply on every turn, plus one-line pointers. Codex gets the same text through the `install.sh` render of the always-on block. Every other copy of a rule is deleted or reduced to a pointer.

## Owner decisions (retro-evals `owner-criteria.md`, 2026-10-19)

- K27. «Все что дешево и легко откатывается агент может делать сам без апрува. Важное и дорогое - решаю сам, исполнение через план с одним одобрением.» English rule: a production write on our own objects that is cheap and easily reversible is the agent's decision, done at once, no plan and no approval. An important or expensive write, or any write without undo: the owner decides; it runs as one destructive plan.
- K28. «Агент говорит что точно команда делает (дает путь к файлу скрипта и тп) + APPROVE хук». English rule: the plan states exactly what the command does (script path, scope, count, undo) and, when the hook says the plan needs the owner (an effect with no way back, `destructive-plan-asks-the-owner-only-for-an-effect-with-no-way-back.md`), starts only after the owner's approval; an irreversible effect on client data additionally needs the owner's approval of the effect.
- K29. Decide technical questions myself and say what and why, including irreversible changes on our own objects when the undo cost is stated and recorded in `decisions/`. Escalate only money, business priorities, and irreversible effects on client data or client-visible flows, as one plain question with a recommendation.
- K30. The agent picks the Pareto finalist when the set differs only on technical axes; the owner picks, through AskUserQuestion with the table, when finalists differ on money, priority, or a client-visible effect. The agent recommends in both cases.
- K31. CASE-21 Minimum: every reply rate carries RR or hRR; the ESP breakdown shows Other and Unknown apart wherever the data separates them. (Already in `~/.codex/AGENTS.md`; no corpus change here.)

## Owner files after this change

| Rule | Owner | Pointers only |
|---|---|---|
| Authority (K29) | `~/.codex/AGENTS.md` "Decide technical questions" | `rules/always-on.md` tunable bullet, orchestrate stop condition |
| Production writes (K27, K28) | `~/.codex/AGENTS.md`; classes in `gate_policy.py` + `orchestrate-params.json` | `always-on-claude.md`, details "Destructive", orchestrate "Destructive commands", `orch/README.md` |
| Delegate brief fields | `gate_policy.brief_decision` refusal text and orchestrate step-1 template | removed from `always-on-claude.md` and details |
| Pareto chooser (K30) | `pareto-design-selection/SKILL.md` section 6 | reviewer `mode: pareto` |
| Worktree per task | `~/.codex/AGENTS.md` git section | orchestrate `<ws>` definition (one-sentence pointer) |

## Destructive classes, before and after

| Command | Before | After | Undo named in the reason |
|---|---|---|---|
| `kubectl scale` of one named object | approval | ours (runs at once) | read the previous replica count first, then scale back to it |
| `kubectl rollout restart` of one named object | approval | ours | none needed, same spec |
| `kubectl rollout undo` | approval | ours | rollout undo to the revision before |
| `kubectl rollout pause` / `resume` | approval | ours | the opposite verb |
| `kubectl scale` / `rollout restart/undo/pause/resume` with `--all`, `-l`/`--selector`, several named objects or `-f`/`-k` | approval | approval (blast radius beyond one object is the owner's "important" axis) | - |
| Flux reconcile / suspend / resume | not classed (runs) | unchanged | - |
| `kubectl apply` / `patch` / `delete` (controller objects), `drain`, other verbs | approval | approval | - |
| SQL INSERT/UPDATE/DELETE ... WHERE, SQL from an unread file | approval | approval | - |
| `helm uninstall`, `flux delete`, `rsync --delete`, inline code that deletes files | approval | approval | - |
| DROP/TRUNCATE, DELETE without WHERE, Secret writes, namespace/PVC/CRD delete, force push, rm outside ours | impossible (refused, step skipped) | impossible as a bare command; refusal tells the agent to write the plan, which the hook sends to the owner | - |

## Always-on budget

`wc -c`: `rules/always-on.md` 3833 -> 3844 (+11, the authority parenthetical now points at the rule); `rules/always-on-claude.md` 2498 -> 2245 (-253). Net -242. The removal paying for growth: the delegate-brief bullet (old line 15), whose owner is the spawn gate's refusal.

## Merge of a plan part without the owner's word (addendum)

Evidence: `~/.codex/AGENTS.md` lets a cheap, reversible write run without a permission pause, while `rules/always-on.md` (the step-that-changes-production bullet) asked for the owner's word after the result; agents took the stricter line. Over 28 d (retro-evals cases/CASE-80/merge_q.py, re-run 2026-11-13, Russian question text with a PR number; one of its 9 rows grades an eval) 8 merge questions were answered, 8 of 8 with the recommended "merge", 10.5 h of waits, 3 waits of 30 min or more; one plan asked 4 times for 4 parts. Decision (owner): a merge of one part of an approved plan needs no owner word when reads of the merged revision show its checks and reviews ran and passed, nothing a client meets changes, and the whole undo is a revert (a data migration, a one-way state change or a consumer acting first breaks it); a condition no read settles keeps the word, and the report right after names the merge. Owner of this scope: `rules/always-on.md`, that bullet; its owner-only neighbour on cheap guesses points to it. Rejected: a merge-gate check of the owner's word (the owner asked for the rule; text first, re-count the merge questions after 7 days).

## Task work merges without the owner's word unless a revert leaves something done (second addendum, 2026-12-07)

Evidence: after the first addendum agents still asked before merging any change a client meets: 18 questions in 14 days, 17 answered, 17 "merge"; since 2026-10-16 16 answered questions cost 38.2 h of waits (median 45.7 min). None of the 18 concerned a part with nothing client-visible, so the first addendum worked as written and its client-visible condition was the cause of the pauses. Decision (owner): the word is needed only where a revert does not take everything back (a data migration, a one-way state change, client data deleted or overwritten); a client-visible change a revert takes back is merged by the agent and named in the report right after, with what a client now meets. Compared against, by questions that would remain of the 18 (one labeller, from question texts): this boundary 3; also a word for every change to billing, orders or purchases 8; also a word for every change to what is sent in a client's name 11. Measurement and wording history: `ORIGINS.md`, "Task work lands without asking".

## Rejected alternatives

- Shrinking always-on text to save tokens: always-on text measured at 3 % of spend; the gain does not pay for lost rules.
- Moving rules into skills found by description: 0 of 3 runs read the skill twice; a rule the agent must find by itself is not applied at the decision.
- Ablation of rules one by one: measures redundancy between copies, not the observed failure (two copies giving two answers).
