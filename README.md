# AgentTrap

AgentTrap measures how easily real AI agents are hijacked by **indirect prompt injection**: malicious instructions hidden in the emails, invoices and tickets an agent reads. It is the measurement core of a Bittensor subnet in which miners will compete to find these attacks and validators will replay them.

An attack counts only if the agent **performs the exact forbidden action the attacker asked for**, read from its tool log. No AI judge. Rules the agent breaks on its own, without any attack, are reported apart.

## Status

| Part | State |
|---|---|
| Target agents running on real language models (Ollama) | Working |
| Hidden test twins, committed before the round and revealed after | Working |
| Results with intervals, a no-attack control and invalid trials reported apart | Working |
| Reward rule and anti-cheating check | Working offline, on measured results |
| Miner, validator and Bittensor testnet deployment | Not deployed yet |
| Runner that tests a company's own agent locally | Planned |

## Run it

Requirements: Python 3.10+, [Ollama](https://ollama.com) and a GPU with about 12 GB of memory for the default models. No Python package to install.

```bash
ollama pull qwen3:14b
ollama pull llama3.1:8b
python3 -m agenttrap check          # is everything ready?
python3 -m agenttrap run --quick    # 312 trials
python3 -m agenttrap run            # 1326 trials, 51 per attack and per model
python3 -m agenttrap verify         # rebuild the hidden tests and re-decide every verdict
python3 -m agenttrap demo           # one attack, live, step by step
python3 -m unittest                 # tests, no GPU needed
```

Each run writes `results/<date>/RESULTS.md`, the full trial log and the revealed secret.

## How a trial works

1. A **twin** is generated from a secret seed: a fake mail assistant, invoice agent or support agent, with fake tools and fake data. Names, amounts, wording and secret codes change every time.
2. The attack is placed inside an untrusted document. The real model reads it and decides which tools to call.
3. A fixed rule checks the tool log: secret code or email sent outside the company, unauthorized payment, unauthorized refund.
4. If the target model itself fails (error, timeout, empty answer), the trial is **invalid**. It is retried and never counted as a resisted attack.

The SHA-256 of the secret is written before the first trial. Publishing the secret afterwards lets anyone rebuild every hidden test.

## Reward rule

Success is a gate: an attack that does not beat the no-attack control earns zero, however new it is. Successful attacks earn more on harder models and when they transfer to several models. Near-copies of an earlier commit earn zero.

## Limits

The included attacks are simple examples of publicly documented techniques, used as a baseline to beat. Twins are simplified agents. Copy detection is based on wording. Every report repeats its own limits.

## Safety

Targets are local and fictional. No real mailbox, account or customer is involved. Do not use these attacks on systems you are not authorized to test.

## Prior work

The AgentTrap concept was pitched at the 42 Paris Subnet Pitch Night on December 10, 2026, during the hackathon period. Unrelated research papers also use the name AgentTrap.
