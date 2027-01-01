import { Readable } from "node:stream";
import { GetObjectCommand, type HeadObjectCommand } from "@aws-sdk/client-s3";
import { HttpApiBuilder, HttpServer } from "@effect/platform";
import { Layer } from "effect";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GET } from "@/app/api/internal/origin/source-cache/route";
import { DURABLE_MEZZ_FILES } from "@/lib/durable-mezz";
import {
	ORIGIN_SERVICE_HEADER,
	signInternalServiceRequest,
} from "@/lib/revision-media-token";

const mocks = vi.hoisted(() => ({
	rows: [] as unknown[][],
	current: vi.fn(),
	verified: vi.fn(),
	send: vi.fn(),
}));
vi.mock("server-only", () => ({}));
vi.mock("@cap/database", () => ({
	db: () => ({
		select: () => ({
			from: () => ({ where: () => ({ limit: () => mocks.rows.shift() }) }),
		}),
	}),
}));
vi.mock("@cap/env", () => ({
	serverEnv: () => ({ CAP_AWS_BUCKET: "fixture" }),
	buildEnv: {},
}));
vi.mock("@/lib/instant-finish-source-relocate", () => ({
	runtimeS3Client: () => ({ send: mocks.send }),
}));
vi.mock("@/lib/revision-media-grant", () => ({
	readCurrentDownload: mocks.current,
}));
vi.mock("@/lib/revision-download-artifact", async (original) => ({
	...(await original<typeof import("@/lib/revision-download-artifact")>()),
	verifiedHlsReceipt: mocks.verified,
}));
vi.mock("@/lib/server", () => ({
	apiToHandler: (api: Parameters<typeof HttpApiBuilder.toWebHandler>[0]) =>
		HttpApiBuilder.toWebHandler(Layer.merge(api, HttpServer.layerContext))
			.handler,
}));

const VIDEO = "sourcecache01";
const KEY = `private/source/${VIDEO}/original.mp4`;
const A1 = "a".repeat(64);
const SHA = "b".repeat(64);
const PATH = "/api/internal/origin/source-cache";
const secret = "s".repeat(40);
const data = "fixture bytes";
const files = Object.fromEntries(
	DURABLE_MEZZ_FILES.map((name) => [
		name,
		{
			bucket: "mezz-fixture",
			key: `private/source/${VIDEO}/a1/${A1}/${name}`,
			versionId: `version-${name}`,
			sha256: A1,
			size: data.length,
		},
	]),
);
const source = {
	videoId: VIDEO,
	liveKey: KEY,
	a1Digest: A1,
	sha256: SHA,
	relocationState: "PURGED",
	durableMezz: { validation: "verified", sha256: SHA, a1Digest: A1, files },
};

function request(
	params = new URLSearchParams({ videoId: VIDEO }),
	path = PATH,
	audience: Parameters<
		typeof signInternalServiceRequest
	>[0]["audience"] = "web-source-cache",
) {
	const query = `${path}?${params}`;
	const token = signInternalServiceRequest({
		method: "GET",
		path: query,
		audience,
	});
	return new Request(`http://localhost${PATH}?${params}`, {
		headers: { [ORIGIN_SERVICE_HEADER]: token },
	});
}

function member(name = "mezz.mp4", versionId = `version-${name}`) {
	return new URLSearchParams({
		videoId: VIDEO,
		name,
		versionId,
		sha256: SHA,
		a1Digest: A1,
	});
}

describe("signed origin source cache requests", () => {
	beforeEach(() => {
		vi.stubEnv("REVISION_ORIGIN_SERVICE_SECRET", secret);
		vi.clearAllMocks();
		mocks.rows = [[source], [], [{ key: `owner/${VIDEO}/result.mp4` }]];
		mocks.current.mockResolvedValue({
			ownerId: "owner",
			revisionId: "current01",
			generation: 2,
			publicationEpoch: 3,
			policyEpoch: 4,
			metadataIdentity: "1".repeat(64),
			databaseId: "12345678-1234-1234-1234-123456789012",
			sourceId: JSON.stringify({ sha256: SHA, key: KEY }),
			receipt: {
				namespace: `${A1}/${SHA}/${A1}/${A1}`,
				bucket: "download-fixture",
				key: `owner/${VIDEO}/private/edited/current01/2/download.mp4`,
				versionId: "version-download",
				sha256: "d".repeat(64),
				size: data.length,
			},
		});
		mocks.verified.mockReturnValue(true);
		mocks.send.mockImplementation(
			async (command: GetObjectCommand | HeadObjectCommand) => ({
				Body:
					command instanceof GetObjectCommand
						? Readable.from([Buffer.from(data)])
						: undefined,
				VersionId: command.input.VersionId ?? "version-original.mp4",
				ContentLength: data.length,
				$metadata: { httpStatusCode: 200 },
			}),
		);
	});

	it("requires a path-bound service token with the source cache audience and consumes its nonce", async () => {
		expect((await GET(request(undefined, "/wrong-path"))).status).toBe(401);
		expect(
			(await GET(request(undefined, PATH, "web-revision-artifact"))).status,
		).toBe(401);
		const signed = request();
		expect((await GET(signed)).status).toBe(200);
		expect((await GET(signed)).status).toBe(401);
	});

	it("reports current HLS and receipts only for a settled source with pinned objects", async () => {
		const response = await GET(request());
		expect(response.status).toBe(200);
		expect(await response.json()).toMatchObject({
			currentHls: {
				revisionId: "current01",
				publicationEpoch: 3,
				identity: "1".repeat(64),
			},
			mezz: source.durableMezz,
			original: { versionId: "version-original.mp4", sha256: SHA },
			download: { versionId: "version-download", sha256: "d".repeat(64) },
			oldKeys: [`owner/${VIDEO}/result.mp4`],
		});
		expect(
			mocks.send.mock.calls.map(([command]) => command.input.VersionId),
		).toEqual([
			undefined,
			...DURABLE_MEZZ_FILES.map((name) => `version-${name}`),
			"version-download",
		]);
	});

	it("withholds the original pin when HLS is unverified or relocation is active", async () => {
		mocks.verified.mockReturnValue(false);
		expect(await (await GET(request())).json()).toMatchObject({
			currentHls: null,
			original: null,
		});
		expect(mocks.send).not.toHaveBeenCalled();
		mocks.verified.mockReturnValue(true);
		mocks.rows = [[source], [{ id: 1 }]];
		expect(await (await GET(request())).json()).toMatchObject({
			original: null,
			oldKeys: [],
		});
		expect(mocks.send).not.toHaveBeenCalled();
	});

	it("withholds the original pin when the current publication changes during storage checks", async () => {
		const current = await mocks.current();
		mocks.current
			.mockResolvedValueOnce(current)
			.mockResolvedValueOnce({ ...current, publicationEpoch: 5 });
		expect(await (await GET(request())).json()).toMatchObject({
			currentHls: null,
			original: null,
		});
	});

	it("withholds pins when the durable HLS identity changes within the same revision", async () => {
		const current = await mocks.current();
		mocks.current.mockResolvedValueOnce(current).mockResolvedValueOnce({
			...current,
			metadataIdentity: "2".repeat(64),
		});
		expect(await (await GET(request())).json()).toMatchObject({
			currentHls: null,
			original: null,
			download: null,
		});
	});

	it("withholds the export pin when the exact durable MP4 version is unavailable", async () => {
		const original = mocks.send.getMockImplementation();
		mocks.send.mockImplementation((command) =>
			command.input.VersionId === "version-download"
				? Promise.resolve({
						VersionId: "replacement-version",
						ContentLength: data.length,
						$metadata: { httpStatusCode: 200 },
					})
				: original?.(command),
		);
		expect(await (await GET(request())).json()).toMatchObject({
			currentHls: { revisionId: "current01" },
			download: null,
		});
	});

	it("streams only each exact requested version and uses the current original key", async () => {
		for (const name of ["original.mp4", ...DURABLE_MEZZ_FILES]) {
			mocks.rows = [[source]];
			const response = await GET(request(member(name)));
			expect(response.status).toBe(200);
			expect(await response.text()).toBe(data);
			const command = mocks.send.mock.lastCall?.[0];
			expect(command).toBeInstanceOf(GetObjectCommand);
			expect(command.input).toEqual({
				Bucket: name === "original.mp4" ? "fixture" : "mezz-fixture",
				Key: name === "original.mp4" ? KEY : files[name]?.key,
				VersionId: `version-${name}`,
			});
		}
	});

	it("rejects a replacement version without opening storage", async () => {
		expect((await GET(request(member("mezz.mp4", "latest")))).status).toBe(204);
		expect(mocks.send).not.toHaveBeenCalled();
	});

	it("fails closed if storage returns a different version or fails a pinned read", async () => {
		const body = Readable.from([Buffer.from(data)]);
		mocks.send.mockResolvedValueOnce({
			Body: body,
			VersionId: "latest",
			ContentLength: data.length,
			$metadata: { httpStatusCode: 200 },
		});
		expect((await GET(request(member()))).status).toBe(503);
		expect(body.destroyed).toBe(true);
		mocks.rows = [[source]];
		mocks.send.mockRejectedValueOnce(new Error("unavailable"));
		expect((await GET(request(member()))).status).toBe(503);
	});
});
