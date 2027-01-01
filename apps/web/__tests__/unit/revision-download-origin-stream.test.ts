import { describe, expect, it, vi } from "vitest";

const transport = vi.hoisted(() => ({
	fetch:
		vi.fn<
			(
				url: string,
				options: { headers: Record<string, string>; signal: AbortSignal },
			) => Promise<Response>
		>(),
}));
vi.mock("undici", () => ({ Agent: class {}, fetch: transport.fetch }));

import {
	ORIGIN_SERVICE_HEADER,
	verifyInternalServiceRequest,
} from "@/lib/revision-media-token";
import {
	httpOriginClient,
	originSourceId,
} from "@/lib/revision-publication-origin";

it("signs a source mezz stream with the prepare cache ID and both digests", async () => {
	vi.stubEnv(
		"REVISION_ORIGIN_SERVICE_SECRET",
		"service-token-service-token-svc01",
	);
	vi.stubEnv("CAP_INSTANT_FINISH_ORIGIN_INTERNAL_URL", "http://origin.test");
	try {
		const upstream = new Response("source-mezz", {
			headers: { "x-cap-mezz-snapshot": "a".repeat(64) },
		});
		transport.fetch.mockResolvedValue(upstream);
		const signal = new AbortController().signal;
		const sourceKey = "private/source/video1234/original";
		const sha256 = "b".repeat(64);
		const a1Digest = "c".repeat(64);
		const client = httpOriginClient();
		expect(client.streamSourceMezz).toBeTypeOf("function");
		const response = await client.streamSourceMezz?.({
			videoId: "video1234",
			sourceKey,
			sha256,
			a1Digest,
			name: "mezz.mp4",
			signal,
		});
		const path = `/internal/sources/video1234/mezz/${originSourceId(sourceKey)}/${sha256}/${a1Digest}/mezz.mp4`;
		const [url, options] = transport.fetch.mock.calls[0] ?? [];
		expect(url).toBe(`http://origin.test${path}`);
		expect(options?.signal).toBe(signal);
		expect(
			verifyInternalServiceRequest(
				options?.headers[ORIGIN_SERVICE_HEADER] ?? "",
				{
					method: "GET",
					path,
				},
			),
		).toBe(true);
		expect(response?.body).toBe(upstream.body);
		expect(response?.headers.get("x-cap-mezz-snapshot")).toBe("a".repeat(64));
	} finally {
		vi.unstubAllEnvs();
	}
});

describe("finalized origin download stream transport", () => {
	it("signs the exact internal GET and passes an unbuffered abortable body through", async () => {
		process.env.REVISION_ORIGIN_SERVICE_SECRET =
			"service-token-service-token-svc01";
		process.env.CAP_INSTANT_FINISH_ORIGIN_INTERNAL_URL = "http://origin.test";
		let pulled = 0;
		const body = new ReadableStream<Uint8Array>(
			{
				pull(stream) {
					pulled += 1;
					stream.enqueue(Buffer.from("edited"));
					stream.close();
				},
			},
			{ highWaterMark: 0 },
		);
		const upstream = new Response(body, {
			status: 200,
			headers: { "content-length": "6", "x-cap-revision-id": "revision1234" },
		});
		const buffer = vi.spyOn(upstream, "arrayBuffer");
		transport.fetch.mockResolvedValue(upstream);
		const controller = new AbortController();
		const signal = controller.signal;
		const deadline = vi.spyOn(AbortSignal, "timeout");
		const client = httpOriginClient();
		if (!client.streamDownload) throw new Error("Missing stream transport");
		const response = await client.streamDownload({
			revisionId: "revision1234",
			signal,
		});
		expect(response.body).toBe(body);
		expect(pulled).toBe(0);
		expect(buffer).not.toHaveBeenCalled();
		const call = transport.fetch.mock.calls[0];
		if (!call) throw new Error("Missing transport call");
		const [url, options] = call;
		expect(url).toBe(
			"http://origin.test/internal/revisions/revision1234/download",
		);
		expect(deadline).not.toHaveBeenCalled();
		expect(options.signal.aborted).toBe(false);
		controller.abort("caller-cancelled");
		expect(options.signal.aborted).toBe(true);
		expect(options.signal.reason).toBe("caller-cancelled");
		deadline.mockRestore();
		expect(
			verifyInternalServiceRequest(
				options.headers[ORIGIN_SERVICE_HEADER] ?? "",
				{ method: "GET", path: "/internal/revisions/revision1234/download" },
			),
		).toBe(true);
		expect(response.headers.get("x-cap-revision-id")).toBe("revision1234");
		expect(await new Response(response.body).text()).toBe("edited");
	});
	it.each([60 * 60 * 1000, 2 * 60 * 60 * 1000])(
		"keeps the download stream alive until the job budget of %i ms expires",
		async (budget) => {
			vi.useFakeTimers();
			try {
				vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
					const controller = new AbortController();
					setTimeout(() => controller.abort(new Error("budget expired")), ms);
					return controller.signal;
				});
				process.env.REVISION_ORIGIN_SERVICE_SECRET =
					"service-token-service-token-svc01";
				process.env.CAP_INSTANT_FINISH_ORIGIN_INTERNAL_URL =
					"http://origin.test";
				transport.fetch.mockResolvedValue(new Response("edited"));
				const signal = AbortSignal.timeout(budget);
				const client = httpOriginClient();
				if (!client.streamDownload) throw new Error("Missing stream transport");
				await client.streamDownload({ revisionId: "revision1234", signal });
				const options = transport.fetch.mock.calls[0]?.[1];
				if (!options) throw new Error("Missing transport call");
				await vi.advanceTimersByTimeAsync(budget - 1);
				expect(options.signal.aborted).toBe(false);
				await vi.advanceTimersByTimeAsync(1);
				expect(options.signal.aborted).toBe(true);
				expect(options.signal.reason).toBe(signal.reason);
			} finally {
				vi.useRealTimers();
			}
		},
	);
	it("retains the 45-minute cap on other origin calls", async () => {
		process.env.REVISION_ORIGIN_SERVICE_SECRET =
			"service-token-service-token-svc01";
		process.env.CAP_INSTANT_FINISH_ORIGIN_INTERNAL_URL = "http://origin.test";
		transport.fetch.mockResolvedValue(new Response("ready"));
		const deadline = vi.spyOn(AbortSignal, "timeout");
		const client = httpOriginClient();
		if (!client.requestDownload) throw new Error("Missing request transport");
		await client.requestDownload({
			videoId: "video1234",
			revisionId: "revision1234",
			signal: new AbortController().signal,
		});
		expect(deadline).toHaveBeenCalledWith(45 * 60 * 1000);
	});
});
