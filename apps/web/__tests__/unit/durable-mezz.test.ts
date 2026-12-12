import { createHash } from "node:crypto";
import { statfs } from "node:fs/promises";
import { Readable } from "node:stream";
import {
	CreateMultipartUploadCommand,
	GetObjectCommand,
	PutObjectCommand,
	type S3Client,
} from "@aws-sdk/client-s3";
import type { SQL } from "drizzle-orm";
import { MySqlDialect } from "drizzle-orm/mysql-core";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { persistRevisionDownload } from "@/lib/revision-download-artifact";
import type { OriginClient } from "@/lib/revision-publication-origin";

vi.mock("server-only", () => ({}));
vi.mock("@cap/database", () => ({ db: () => ({}) }));
vi.mock("@cap/env", () => ({
	serverEnv: () => ({ CAP_AWS_BUCKET: "fixture" }),
	buildEnv: {},
}));
vi.mock("node:fs/promises", async (original) => ({
	...(await original<typeof import("node:fs/promises")>()),
	statfs: vi.fn(),
}));
const { runtimeS3Client } = vi.hoisted(() => ({ runtimeS3Client: vi.fn() }));
vi.mock("@/lib/instant-finish-source-relocate", () => ({ runtimeS3Client }));

const files = [
	"mezz.mp4",
	"mezz.source-bind.json",
	"mezz.prep.json",
	"mezz.keyframes.json",
	"mezz.frames.json",
];

const mp4 = Buffer.from("exact A1 bytes");
const changed = Buffer.from("replacement A1 bytes");
const keyframes = Buffer.from('[{"index":0,"pts":0}]');
const stamp = 1_800_000_000_000;
const dialect = new MySqlDialect();
const workerModule = "../../lib/durable-mezz";
let worker: typeof import("@/lib/durable-mezz");

function sha(bytes: Buffer) {
	return createHash("sha256").update(bytes).digest("hex");
}

function row(videoId = "videofixture01") {
	return {
		videoId,
		liveKey: `private/source/${videoId}/original`,
		a1Digest: sha(mp4),
		sha256: "a".repeat(64),
		durableMezz: null as Record<string, unknown> | null,
	};
}

function database(
	rows: ReturnType<typeof row>[],
	onReceipt?: (source: ReturnType<typeof row>) => void,
) {
	const select = vi.fn(() => ({
		from: () => ({
			where: (condition: SQL) => {
				const query = dialect.sqlToQuery(condition);
				return {
					orderBy: () => ({
						limit: async (count: number) =>
							rows
								.filter(
									(source) => source.videoId > String(query.params[0] ?? ""),
								)
								.slice(0, count)
								.map((source) => ({ ...source })),
					}),
					for: async (mode: string, options: { skipLocked: boolean }) => {
						expect(mode).toBe("update");
						expect(options.skipLocked).toBe(true);
						return rows
							.filter((source) => source.videoId === query.params[0])
							.map((source) => ({ ...source }));
					},
				};
			},
		}),
	}));
	const update = () => ({
		set: (value: { durableMezz: Record<string, unknown> }) => ({
			where: async (condition: SQL) => {
				const query = dialect.sqlToQuery(condition);
				const [id, sourceSha, a1Digest, leaseToken] = query.params;
				const source = rows.find((item) => item.videoId === id);
				if (!source) return;
				if (query.params.length > 1) {
					expect(query.sql).toContain("'$.leaseToken'");
					expect(query.sql).toContain("'$.leaseUntilMs'");
					if (
						source.sha256 !== sourceSha ||
						source.a1Digest !== a1Digest ||
						source.durableMezz?.leaseToken !== leaseToken ||
						Number(source.durableMezz?.leaseUntilMs) <= Date.now()
					)
						return;
				}
				source.durableMezz = value.durableMezz;
				if (value.durableMezz.validation === "verified") onReceipt?.(source);
			},
		}),
	});
	const db = {
		select,
		update,
		transaction: async (
			run: (tx: { select: typeof select; update: typeof update }) => unknown,
		) => run({ select, update }),
	};
	return {
		db: db as unknown as Parameters<typeof worker.createDurableMezzSweep>[0],
		select,
	};
}

function fixtureOrigin(
	resolve?: (
		input: Parameters<NonNullable<OriginClient["streamSourceMezz"]>>[0],
	) =>
		| {
				status?: number;
				snapshot?: string;
				bytes?: Buffer;
				size?: number;
				routeMissing?: boolean;
				retryAfter?: string;
		  }
		| undefined,
) {
	const streamSourceMezz = vi.fn<NonNullable<OriginClient["streamSourceMezz"]>>(
		async (input) => {
			const override = resolve?.(input);
			const defaults: Record<string, Buffer> = {
				"mezz.mp4": input.a1Digest === sha(changed) ? changed : mp4,
				"mezz.source-bind.json": Buffer.from(
					JSON.stringify({
						source_sha256: input.sha256,
						mezz_sha256: input.a1Digest,
					}),
				),
				"mezz.prep.json": Buffer.from(
					JSON.stringify({
						mezz_sha256: input.a1Digest,
						index_sha256: sha(keyframes),
					}),
				),
				"mezz.keyframes.json": keyframes,
				"mezz.frames.json": Buffer.from('{"pts_tick":[0],"dur_tick":[1]}'),
			};
			const bytes = override?.bytes ?? defaults[input.name];
			if (!bytes) throw new Error(`Unknown fixture file ${input.name}`);
			return {
				status: override?.status ?? 200,
				headers: new Headers({
					"Content-Length": String(override?.size ?? bytes.length),
					"X-Cap-Mezz-Snapshot": override?.snapshot ?? "b".repeat(64),
					...(override?.routeMissing ? {} : { "X-Cap-Mezz-Route": "1" }),
					...(override?.retryAfter
						? { "Retry-After": override.retryAfter }
						: {}),
				}),
				body: new Response(new Uint8Array(bytes)).body,
			};
		},
	);
	return {
		prepareRevision: vi.fn(),
		selectFrames: vi.fn(),
		fetchArtifact: vi.fn(),
		streamSourceMezz,
	};
}

function storage(
	options: {
		failure?: "version" | "checksum" | "write";
		onRead?: (key: string) => void | Promise<void>;
	} = {},
) {
	const objects = new Map<string, { bytes: Buffer; key: string }>();
	const completedReads: string[] = [];
	const send = vi.fn(async (command: PutObjectCommand | GetObjectCommand) => {
		if (command instanceof PutObjectCommand) {
			if (options.failure === "write") throw new Error("S3 write failed");
			const versionId = `version-${objects.size + 1}`;
			objects.set(versionId, {
				bytes: Buffer.from(command.input.Body as Uint8Array),
				key: command.input.Key ?? "",
			});
			return { VersionId: versionId };
		}
		expect(command).toBeInstanceOf(GetObjectCommand);
		const versionId = command.input.VersionId ?? "";
		const item = objects.get(versionId);
		if (!item) throw new Error("missing pinned version");
		expect(command.input.Key).toBe(item.key);
		await options.onRead?.(item.key);
		const bytes =
			options.failure === "checksum"
				? Buffer.alloc(item.bytes.length)
				: item.bytes;
		return {
			VersionId: options.failure === "version" ? "wrong-version" : versionId,
			ContentLength: bytes.length,
			$metadata: { httpStatusCode: 200 },
			Body: Readable.from(
				(async function* () {
					yield bytes;
					completedReads.push(versionId);
				})(),
			),
		};
	});
	runtimeS3Client.mockReturnValue({ send } as unknown as S3Client);
	return { completedReads, objects, send };
}

function sweep(db: ReturnType<typeof database>["db"], origin: OriginClient) {
	return worker.createDurableMezzSweep(db, origin);
}

beforeEach(async () => {
	worker = await import(workerModule);
	vi.spyOn(Date, "now").mockReturnValue(stamp);
	vi.spyOn(console, "error").mockImplementation(() => {});
	vi.mocked(statfs).mockResolvedValue({
		bavail: 4 * 1024 * 1024,
		bsize: 4096,
		blocks: 0,
		bfree: 0,
		ffree: 0,
		files: 0,
		type: 0,
	});
});

describe("durable mezz worker", () => {
	it("commits all five receipts after consuming and checking the pinned readbacks", async () => {
		const source = row();
		const onReceipt = vi.fn(() => expect(store.completedReads).toHaveLength(5));
		const store = storage({
			onRead: () => expect(source.durableMezz?.validation).toBeUndefined(),
		});
		const { db } = database([source], onReceipt);
		const origin = fixtureOrigin();
		const run = sweep(db, origin);
		await run();
		const receipt = source.durableMezz?.files as Record<string, unknown>;
		expect(onReceipt).toHaveBeenCalledOnce();
		expect(Object.keys(receipt)).toEqual(files);
		for (const [versionId, { key, bytes }] of store.objects) {
			const name = key.split("/").at(-1) ?? "";
			expect(receipt[name]).toEqual({
				bucket: "fixture",
				key: `private/source/${source.videoId}/a1/${source.a1Digest}/${name}`,
				versionId,
				sha256: sha(bytes),
				size: bytes.length,
			});
		}
		expect(receipt["mezz.mp4"]).toMatchObject({ sha256: source.a1Digest });
		await run();
		expect(origin.streamSourceMezz).toHaveBeenCalledTimes(5);
	});

	it.each(["version", "checksum", "write"] as const)(
		"alerts and backs off without a receipt on a B2 %s failure",
		async (failure) => {
			const source = row();
			const { db } = database([source]);
			storage({ failure });
			const origin = fixtureOrigin();
			const run = sweep(db, origin);
			await run();
			expect(source.durableMezz).toMatchObject({
				attempts: 1,
				notBeforeMs: stamp + 30_000,
			});
			expect(source.durableMezz?.files).toBeUndefined();
			expect(console.error).toHaveBeenCalledWith(
				"cap-durable-mezz-failed",
				source.videoId,
				{
					version: "DownloadReadbackIdentityMismatch",
					checksum: "DownloadReadbackMismatch",
					write: "Error",
				}[failure],
			);
			await run();
			expect(origin.streamSourceMezz).toHaveBeenCalledOnce();
		},
	);

	it("rejects a mezz checksum mismatch before upload", async () => {
		const source = row();
		const { db } = database([source]);
		const store = storage();
		await sweep(
			db,
			fixtureOrigin(() => ({ bytes: changed })),
		)();
		expect(store.send).not.toHaveBeenCalled();
		expect(source.durableMezz?.files).toBeUndefined();
		expect(console.error).toHaveBeenCalledWith(
			"cap-durable-mezz-failed",
			source.videoId,
			"DownloadChecksumMismatch",
		);
	});

	it("rejects sidecars that come from a different source snapshot", async () => {
		const source = row();
		const { db } = database([source]);
		const store = storage();
		await sweep(
			db,
			fixtureOrigin(({ name }) =>
				name === "mezz.prep.json" ? { snapshot: "c".repeat(64) } : undefined,
			),
		)();
		expect(store.completedReads).toHaveLength(2);
		expect(source.durableMezz?.files).toBeUndefined();
		expect(console.error).toHaveBeenCalledWith(
			"cap-durable-mezz-failed",
			source.videoId,
			"OriginMezzSnapshotMismatch",
		);
	});

	it.each([
		["mezz.source-bind.json", "source_sha256"],
		["mezz.source-bind.json", "mezz_sha256"],
		["mezz.prep.json", "mezz_sha256"],
		["mezz.keyframes.json", "pts"],
	] as const)(
		"refuses a stable snapshot with a stale %s %s",
		async (file, field) => {
			const source = row();
			const onReceipt = vi.fn();
			const { db } = database([source], onReceipt);
			storage();
			await sweep(
				db,
				fixtureOrigin(({ name }) =>
					name === file
						? {
								bytes: Buffer.from(
									JSON.stringify({
										source_sha256: source.sha256,
										mezz_sha256: source.a1Digest,
										index_sha256: sha(keyframes),
										[field]: "c".repeat(64),
									}),
								),
							}
						: undefined,
				),
			)();
			expect(onReceipt).not.toHaveBeenCalled();
			expect(source.durableMezz?.files).toBeUndefined();
		},
	);

	it.each(["a1Digest", "sha256"] as const)(
		"ignores a verified receipt after %s changes and uploads a new version",
		async (field) => {
			const source = row();
			const { db } = database([source]);
			const origin = fixtureOrigin();
			const store = storage();
			const run = sweep(db, origin);
			await run();
			source[field] = field === "a1Digest" ? sha(changed) : "c".repeat(64);
			expect(source.durableMezz?.[field]).not.toBe(source[field]);
			await run();
			expect(source.durableMezz).toMatchObject({
				validation: "verified",
				[field]: source[field],
				files: { "mezz.mp4": { versionId: "version-6" } },
			});
			expect(store.completedReads).toHaveLength(10);
		},
	);

	it("fences an identity change after upload and before writing the receipt", async () => {
		const source = row();
		const onReceipt = vi.fn();
		const { db } = database([source], onReceipt);
		let replace = true;
		storage({
			onRead: (key) => {
				if (replace && key.endsWith("/mezz.frames.json")) {
					source.a1Digest = sha(changed);
					replace = false;
				}
			},
		});
		const run = sweep(db, fixtureOrigin());
		await run();
		expect(onReceipt).not.toHaveBeenCalled();
		expect(source.durableMezz?.files).toBeUndefined();
		await run();
		expect(onReceipt).toHaveBeenCalledOnce();
		expect(source.durableMezz?.a1Digest).toBe(sha(changed));
	});

	it("starts at most two sources per pass and coalesces overlapping ticks", async () => {
		const sources = Array.from({ length: 5 }, (_, i) =>
			row(`videofixture0${i}`),
		);
		const { db } = database(sources);
		const store = storage();
		const run = sweep(db, fixtureOrigin());
		const pass = run();
		expect(run()).toBe(pass);
		await pass;
		expect(store.completedReads).toHaveLength(10);
		expect(sources[2]?.durableMezz).toBeNull();
		await run();
		expect(store.completedReads).toHaveLength(20);
		await run();
		expect(store.completedReads).toHaveLength(25);
	});

	it.each([404, 409])(
		"continues after origin %s and alerts once per binding",
		async (status) => {
			const missing = row("videofixture01");
			const healthy = row("videofixture02");
			const { db } = database([missing, healthy]);
			const origin = fixtureOrigin(({ videoId }) =>
				videoId === missing.videoId ? { status } : undefined,
			);
			storage();
			const run = sweep(db, origin);
			await run();
			expect(missing.durableMezz).toMatchObject({
				attempts: 1,
				notBeforeMs: stamp + 30_000,
			});
			expect(missing.durableMezz?.files).toBeUndefined();
			expect(healthy.durableMezz?.validation).toBe("verified");
			await run();
			await run();
			expect(origin.streamSourceMezz).toHaveBeenCalledTimes(6);
			vi.mocked(Date.now).mockReturnValue(stamp + 30_001);
			await run();
			expect(origin.streamSourceMezz).toHaveBeenCalledTimes(7);
			expect(missing.durableMezz?.attempts).toBe(2);
			expect(console.error).toHaveBeenCalledExactlyOnceWith(
				"cap-durable-mezz-failed",
				missing.videoId,
				"OriginMezzUnavailable",
			);
		},
	);

	it.each([405, 404])(
		"stops the pass on route %s and alerts once per outage",
		async (status) => {
			const sources = Array.from({ length: 150 }, (_, i) =>
				row(`videofixture${String(i).padStart(3, "0")}`),
			);
			const { db, select } = database(sources);
			const store = storage();
			let unavailable = true;
			const origin = fixtureOrigin(() =>
				unavailable ? { status, routeMissing: true } : undefined,
			);
			const run = sweep(db, origin);
			await run();
			expect(origin.streamSourceMezz).toHaveBeenCalledOnce();
			expect(select).toHaveBeenCalledTimes(2);
			for (let tick = 1; tick < 160; tick++) {
				vi.mocked(Date.now).mockReturnValue(stamp + tick * 1500);
				await run();
			}
			expect(origin.streamSourceMezz).toHaveBeenCalledTimes(4);
			expect(console.error).toHaveBeenCalledOnce();
			expect(store.send).not.toHaveBeenCalled();
			expect(sources[1]?.durableMezz).toBeNull();
			unavailable = false;
			vi.mocked(Date.now).mockReturnValue(stamp + 450_000);
			await run();
			expect(sources[0]?.durableMezz?.validation).toBe("verified");
			expect(sources[1]?.durableMezz?.validation).toBe("verified");
			unavailable = true;
			await run();
			expect(console.error).toHaveBeenCalledTimes(2);
		},
	);

	it("backs off on export 503 Retry-After without an alert", async () => {
		const source = row();
		const { db } = database([source, row("videofixture02")]);
		let busy = true;
		const origin = fixtureOrigin(() =>
			busy ? { status: 503, retryAfter: "2" } : undefined,
		);
		const store = storage();
		const run = sweep(db, origin);
		await run();
		vi.mocked(Date.now).mockReturnValue(stamp + 1999);
		await run();
		expect(origin.streamSourceMezz).toHaveBeenCalledOnce();
		expect(store.send).not.toHaveBeenCalled();
		expect(console.error).not.toHaveBeenCalled();
		busy = false;
		vi.mocked(Date.now).mockReturnValue(stamp + 2000);
		await run();
		expect(source.durableMezz?.validation).toBe("verified");
	});

	it("skips the pass when scratch space is below the reserve", async () => {
		const { db, select } = database([row()]);
		const origin = fixtureOrigin();
		vi.mocked(statfs).mockResolvedValueOnce({
			...(await statfs(".")),
			bavail: 0,
		});
		await sweep(db, origin)();
		expect(select).not.toHaveBeenCalled();
		expect(origin.streamSourceMezz).not.toHaveBeenCalled();
	});

	it("yields the pass when there is space for the reserve but not the spool", async () => {
		const source = row();
		const { db } = database([source, row("videofixture02")]);
		const origin = fixtureOrigin(() => ({ size: 9 * 1024 * 1024 }));
		const store = storage();
		const space = await statfs(".");
		vi.mocked(statfs).mockResolvedValue({
			...space,
			bavail: (10 * 1024 ** 3) / space.bsize,
		});
		await sweep(db, origin)();
		expect(origin.streamSourceMezz).toHaveBeenCalledOnce();
		expect(store.send).not.toHaveBeenCalled();
		expect(source.durableMezz?.leaseToken).toBeUndefined();
		expect(source.durableMezz?.files).toBeUndefined();
		expect(console.error).not.toHaveBeenCalled();
	});

	it("reserves scratch shared by a revision download and a concurrent mezz sweep", async () => {
		const bytes = Buffer.alloc(8 * 1024 ** 2 + 1);
		const source = row();
		source.a1Digest = sha(bytes);
		const { db } = database([source]);
		const origin = fixtureOrigin(({ name }) =>
			name === "mezz.mp4" ? { bytes } : undefined,
		);
		const run = sweep(db, origin);
		vi.mocked(statfs).mockResolvedValue({
			...(await statfs(".")),
			bavail: 10 * 1024 ** 3 + 10 * 1024 ** 2,
			bsize: 1,
		});
		const send = vi.fn(async (command: CreateMultipartUploadCommand) => {
			expect(command).toBeInstanceOf(CreateMultipartUploadCommand);
			return {};
		});
		const client = { send } as unknown as S3Client;
		runtimeS3Client.mockReturnValue(client);
		const identity = {
			ownerId: "owner1234",
			videoId: "video1234",
			revisionId: "revision1234",
			generation: 1,
			sourceId: "source1234",
		};
		await expect(
			persistRevisionDownload({
				identity,
				origin: {
					...origin,
					streamDownload: async () => ({
						status: 200,
						headers: new Headers({
							"Content-Length": String(bytes.length),
							"X-Cap-Video-Id": identity.videoId,
							"X-Cap-Revision-Id": identity.revisionId,
							"X-Cap-Source-Id": identity.sourceId,
							"X-Cap-Generation": String(identity.generation),
							"X-Cap-Namespace": Array(4).fill("a".repeat(64)).join("/"),
						}),
						body: new ReadableStream<Uint8Array>(
							{
								async pull(controller) {
									await run();
									controller.enqueue(bytes);
									controller.close();
								},
							},
							{ highWaterMark: 0 },
						),
					}),
				},
				signal: new AbortController().signal,
				client,
				bucket: "fixture",
			}),
		).rejects.toThrow("DownloadMultipartIdentityMissing");
		expect(origin.streamSourceMezz).toHaveBeenCalledOnce();
		expect(send).toHaveBeenCalledOnce();
		expect(console.error).not.toHaveBeenCalled();
		await run();
		await run();
		expect(send).toHaveBeenCalledTimes(2);
		expect(send.mock.lastCall?.[0].input.Key).toContain("/mezz.mp4");
	});
});
