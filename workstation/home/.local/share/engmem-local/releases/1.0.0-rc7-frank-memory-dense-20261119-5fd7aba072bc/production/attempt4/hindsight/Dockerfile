FROM sha256:ba1323e7adffd6883b8ffc6621716ea3300ea46f81085560a7c0a6f8208403b7
LABEL engmem.attempt="attempt4-jobs" engmem.retain-policy="job-gate-v1" org.opencontainers.image.revision="fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5+engmem-job-overlay+bounded-retain-v1+gate-budgeted-reflect-v1"
COPY --chown=1000:1000 overlay/hindsight_api/config.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/config.py
COPY --chown=1000:1000 overlay/hindsight_api/engmem_retain_policy.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engmem_retain_policy.py
COPY --chown=1000:1000 overlay/hindsight_api/engine/providers/openai_compatible_llm.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engine/providers/openai_compatible_llm.py
COPY --chown=1000:1000 overlay/hindsight_api/engine/retain/fact_extraction.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engine/retain/fact_extraction.py
COPY --chown=1000:1000 overlay/hindsight_api/engmem_reflect_policy.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engmem_reflect_policy.py
COPY --chown=1000:1000 overlay/hindsight_api/engine/reflect/tokenization.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engine/reflect/tokenization.py
COPY --chown=1000:1000 overlay/hindsight_api/engine/reflect/tools.py /candidate/venv/lib/python3.12/site-packages/hindsight_api/engine/reflect/tools.py
ENV ENGMEM_REQUIRE_JOBS=true
