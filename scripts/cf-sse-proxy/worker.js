// Cloudflare Worker: SSE proxy for Odoo Agentic Headless browser clients.
// Bridges browser EventSource (no Odoo API key exposure) → Odoo /events/stream.
//
// Deploy:  cd scripts/cf-sse-proxy && wrangler deploy
// Secrets: wrangler secret put ODOO_API_KEY
//          wrangler secret put CF_CLIENT_SECRET   (optional; skips auth if unset)
//
// Browser usage:
//   const src = new EventSource(
//     'https://odoo-agentic-sse.<account>.workers.dev/events/stream',
//     { headers: { Authorization: 'Bearer <client-secret>' } }
//   );
//   src.addEventListener('business_event', e => console.log(JSON.parse(e.data)));
//   // On reconnect EventSource sends Last-Event-ID automatically — proxy uses it as cursor.

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === 'OPTIONS') {
      return corsPreflightResponse(env);
    }

    // Optional client auth via CF_CLIENT_SECRET secret
    const clientSecret = env.CF_CLIENT_SECRET;
    if (clientSecret) {
      const auth = request.headers.get('Authorization') || '';
      const token = auth.startsWith('Bearer ') ? auth.slice(7) : '';
      if (token !== clientSecret) {
        return new Response('Unauthorized', {
          status: 401,
          headers: corsHeaders(env),
        });
      }
    }

    if (url.pathname !== '/events/stream') {
      return new Response(
        JSON.stringify({ error: 'not_found', path: url.pathname }),
        { status: 404, headers: { 'Content-Type': 'application/json', ...corsHeaders(env) } },
      );
    }

    // Cursor: Last-Event-ID (auto-sent by EventSource on reconnect) takes priority
    const since =
      request.headers.get('Last-Event-ID') ||
      url.searchParams.get('since') ||
      '';

    const filterDomain = url.searchParams.get('filter_domain') || '';
    // max_polls=3 at 4s each → ~12s per Worker invocation; browser auto-reconnects after
    const maxPolls = Math.min(parseInt(url.searchParams.get('max_polls') || '3', 10), 10);
    const pollInterval = Math.min(parseInt(url.searchParams.get('poll_interval') || '4', 10), 10);

    const odooBase = (env.ODOO_BASE_URL || 'http://localhost:8069').replace(/\/$/, '');
    const odooKey = env.ODOO_API_KEY || '';

    const streamParams = new URLSearchParams({
      max_polls: String(maxPolls),
      poll_interval: String(pollInterval),
    });
    if (since) streamParams.set('since', since);
    if (filterDomain) streamParams.set('filter_domain', filterDomain);

    const odooUrl = `${odooBase}/agentic/v1/events/stream?${streamParams}`;

    let odooResp;
    try {
      odooResp = await fetch(odooUrl, {
        headers: {
          Authorization: `Bearer ${odooKey}`,
          Accept: 'text/event-stream',
        },
      });
    } catch (e) {
      return sseErrorResponse('odoo_unreachable', e.message, env);
    }

    if (!odooResp.ok) {
      const body = await odooResp.text().catch(() => '');
      return sseErrorResponse('odoo_error', `HTTP ${odooResp.status}: ${body.slice(0, 200)}`, env);
    }

    // Pump Odoo SSE body through to the browser via TransformStream
    const { readable, writable } = new TransformStream();
    const writer = writable.getWriter();
    const encoder = new TextEncoder();

    const pump = async () => {
      const reader = odooResp.body.getReader();
      try {
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          await writer.write(value);
        }
      } catch (e) {
        const errLine = `event: proxy_error\ndata: ${JSON.stringify({ error: e.message })}\nretry: 5000\n\n`;
        await writer.write(encoder.encode(errLine)).catch(() => {});
      } finally {
        await writer.close().catch(() => {});
      }
    };

    // Start pump — do not await; let it run while we return the streaming response
    pump();

    return new Response(readable, {
      status: 200,
      headers: {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache, no-transform',
        'X-Accel-Buffering': 'no',
        ...corsHeaders(env),
      },
    });
  },
};

function corsHeaders(env) {
  return {
    'Access-Control-Allow-Origin': env.CORS_ORIGIN || '*',
    'Access-Control-Allow-Headers': 'Authorization, Last-Event-ID, Cache-Control',
    'Access-Control-Allow-Methods': 'GET, OPTIONS',
  };
}

function corsPreflightResponse(env) {
  return new Response(null, { status: 204, headers: corsHeaders(env) });
}

function sseErrorResponse(type, msg, env) {
  const data = JSON.stringify({ error: msg, retry_after_ms: 5000 });
  const body = `event: ${type}\ndata: ${data}\nretry: 5000\n\n`;
  return new Response(body, {
    status: 200,
    headers: {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      ...corsHeaders(env),
    },
  });
}
