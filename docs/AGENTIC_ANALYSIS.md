# Odoo Agentic Headless — Análisis comparativo vs Odoo base

_Generado: 2026-09-04_

## Qué es

Fork limpio de Odoo 19.0 (`vendor/odoo`, sin modificaciones) más un módulo custom propio, `custom_addons/agentic_headless`, que expone Odoo como una API JSON "headless" pensada para que agentes de IA lo operen sin pasar por la UI web. Proyecto individual de Gastón, arrancó en junio 2026, 118 commits con disciplina de "daily loop" (tickets AH-00xx, `BACKLOG.md`, notas diarias en `memory/`).

## Diferencial concreto vs Odoo base

Nada de esto existe en Odoo estándar:

- **39 endpoints API** propios (`controllers/main.py`, ~7.950 líneas): `business_snapshot`, `business_cockpit`, `business_events`, `nl_search` (búsqueda en lenguaje natural), `action_plan`/`execute_plan` (planificación con aprobación previa), `approval_requests`, `audit_query`/`audit_logs`, `entity_summary`/`entity_timeline`, `watchlist`, `agent_digest`, `saas_onboarding`, `multi_company_readiness`, `okf_bundle`, SSE `/agentic/v1/events/stream`.
- **Servidor MCP real** (`cloudflare/worker.js`): traduce el protocolo MCP a la API de Odoo — cualquier cliente MCP (Claude, GEAI) puede operar Odoo directamente con tools nativas (`odoo_business_snapshot`, `odoo_action_plan`, `odoo_execute_plan`, `odoo_risk_classification`, `odoo_okf_bundle`).
- **Open Knowledge Format (OKF)**: exporta el estado del negocio como wiki en Markdown navegable por agentes.
- **Guardrails agénticos**: clasificador de riesgo por operación, permisos vía API keys, aprobaciones durables con checklist de rollback, scoping multi-tenant, auditoría de 90 días, hook de pre-commit que valida consistencia entre operaciones permitidas y tools MCP.
- **Material de producto propio**: `docs/MANIFESTO.md` ("The Next ERP Has No Screens First"), `docs/BENCHMARK.md` (50–500x más rápido que navegar la UI), `docs/DEMO_SCRIPT.md` (demo de 7 min "SAP replacement").

## Madurez

Buena disciplina para ser un side project: 1.099 líneas de tests nativos (`TransactionCase`), pre-commit hook de sync-check, benchmarks reproducibles. Pero:

- Bugs activos documentados en el propio backlog (ej: `call()` falla con `TypeError` en la mayoría de métodos por falta de `.browse()`, parcheado solo ad hoc en algunos casos).
- Multi-company parcheado endpoint por endpoint, no de forma transversal.
- Sin CI visible, sin deployment productivo real, sin revisión de seguridad externa.
- Sin UI más allá de una pantalla de aprobaciones móvil.

## Recomendación

**No promocionarlo tal cual está hoy.** La propuesta de valor es genuina y poco común en el ecosistema Odoo (headless + MCP + guardrails de riesgo), y el material de pitch ya está redactado en tono de producto. Pero antes de ofrecerlo comercialmente falta:

1. Cerrar bugs conocidos (el de `call()` es crítico).
2. Hardening de seguridad con revisión externa antes de tocar datos reales de clientes.
3. Onboarding self-service (hoy es todo scripts docker locales).
4. Validación con al menos un caso de uso real fuera del entorno de desarrollo del autor.

Tratarlo como **beta técnica avanzada** para pitch a inversores/partners, no como oferta comercial lista para clientes.
