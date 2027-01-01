"""AI gateway (TR-ARC-08, TR-AI-01 to TR-AI-07): every model call goes through this package.

- prompts.py      versioned prompt files: load_prompt(), PromptTemplate (TR-AI-01, TR-AI-04)
- providers.py    the provider contract and the deterministic StubProvider (TR-ARC-08)
- gateway.py      run_task(): the one entry point for a model call (TR-AI-02 to TR-AI-06)
- cost.py         daily cost limit per organisation (TR-AI-07)
- suggestions.py  a person accepts or rejects a suggestion (REQ-GEN-12)
- prompt_files/   the gateway's own prompt (the repair prompt of TR-AI-05)

Modules define their task (AiTask) and their prompt file, call run_task() from a service
or a job, and never call a provider themselves. Domain modules never import this package
(EC-17, REQ-GEN-13; import contract in pyproject.toml).
"""
