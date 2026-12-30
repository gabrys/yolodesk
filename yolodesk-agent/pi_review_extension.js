// Pi extension of OpenRouter script reviews; review_python.py passes it with -e. Reviews do not
// load pi_yolodesk_extension.js: they have no tools to approve and must not show up as sessions.

// No output limit, for the reason given at dropOpenrouterLimit in pi_yolodesk_extension.js, and
// only providers that neither keep the script nor train on it.
export function reviewPayload(payload) {
  const { max_tokens, max_completion_tokens, ...rest } = payload;
  return { ...rest, provider: { ...rest.provider, zdr: true, data_collection: "deny" } };
}

export default function (pi) {
  pi.on("before_provider_request", event => reviewPayload(event.payload));
}
