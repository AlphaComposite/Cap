import {
	HttpApi,
	HttpApiBuilder,
	HttpApiEndpoint,
	HttpApiGroup,
	HttpServerResponse,
} from "@effect/platform";
import { Effect, Layer } from "effect";
import { readOriginSourceCache } from "@/lib/origin-source-cache";
import {
	ORIGIN_SERVICE_HEADER,
	REVISION_MEDIA_GRANT_SKEW_SECONDS,
	verifyInternalServiceRequest,
} from "@/lib/revision-media-token";
import { apiToHandler } from "@/lib/server";

export const dynamic = "force-dynamic";
const PATH = "/api/internal/origin/source-cache";
const headers = { "Cache-Control": "private, no-store" };
const seenNonces = new Map<string, number>();

function read(request: Request) {
	return Effect.gen(function* () {
		const url = new URL(request.url);
		const token = request.headers.get(ORIGIN_SERVICE_HEADER) ?? "";
		if (
			url.search.length > 2048 ||
			!verifyInternalServiceRequest(token, {
				method: "GET",
				path: `${PATH}${url.search}`,
				audience: "web-source-cache",
			})
		)
			return new Response(null, { status: 401, headers });
		const { nonce, exp } = JSON.parse(
			Buffer.from(token.split(".")[0] ?? "", "base64url").toString("utf8"),
		);
		const now = Math.floor(Date.now() / 1000);
		for (const [used, expiry] of seenNonces) {
			if (expiry < now) seenNonces.delete(used);
		}
		if (typeof nonce !== "string" || !nonce || seenNonces.has(nonce))
			return new Response(null, { status: 401, headers });
		seenNonces.set(nonce, exp + REVISION_MEDIA_GRANT_SKEW_SECONDS);
		return yield* Effect.promise(() =>
			readOriginSourceCache(url.searchParams, request.signal),
		);
	}).pipe(
		Effect.catchAllCause(() =>
			Effect.succeed(new Response(null, { status: 503, headers })),
		),
	);
}

class Api extends HttpApi.make("OriginSourceCache").add(
	HttpApiGroup.make("root").add(
		HttpApiEndpoint.get("get")`/api/internal/origin/source-cache`,
	),
) {}
const ApiLive = HttpApiBuilder.api(Api).pipe(
	Layer.provide(
		HttpApiBuilder.group(Api, "root", (handlers) =>
			handlers.handleRaw("get", ({ request }) => {
				if (!(request.source instanceof Request))
					return Effect.succeed(HttpServerResponse.empty({ status: 400 }));
				return read(request.source).pipe(
					Effect.map((response) =>
						HttpServerResponse.raw(response.body, {
							status: response.status,
							headers: response.headers,
						}),
					),
				);
			}),
		),
	),
);
export const GET = apiToHandler(ApiLive);
