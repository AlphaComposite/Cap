import { createHash } from "node:crypto";
import { mkdtemp, open, statfs } from "node:fs/promises";
import { tmpdir } from "node:os";
import { Readable } from "node:stream";
import {
	AbortMultipartUploadCommand,
	CompleteMultipartUploadCommand,
	CreateMultipartUploadCommand,
	GetObjectCommand,
	HeadObjectCommand,
	PutObjectCommand,
	type S3Client,
	UploadPartCommand,
} from "@aws-sdk/client-s3";
import { describe, expect, it, vi } from "vitest";

vi.mock("node:fs/promises", async (importOriginal) => {
	const fs = await importOriginal<typeof import("node:fs/promises")>();
	return {
		...fs,
		mkdtemp: vi.fn(fs.mkdtemp),
		open: vi.fn(fs.open),
		statfs: vi.fn(async () => ({ bavail: 4 * 1024 * 1024, bsize: 4096 })),
	};
});
vi.mock("@/lib/instant-finish-source-relocate", () => ({
	runtimeS3Client: () => {
		throw new Error("Unexpected runtime storage");
	},
}));
vi.mock("@cap/env", () => ({ serverEnv: () => ({}) }));

import {
	type DownloadReceipt,
	downloadRange,
	hlsArtifactNames,
	persistRevisionDownload,
	persistRevisionHls,
	persistVerifiedArtifact,
	readDurableHlsArtifact,
	streamDurableDownload,
	verifiedDownloadReceipt,
	verifiedHlsReceipt,
} from "@/lib/revision-download-artifact";
import type { OriginClient } from "@/lib/revision-publication-origin";

const identity = {
	ownerId: "owner1234",
	videoId: "video1234",
	revisionId: "revision1234",
	generation: 7,
	sourceId: "source1234",
};
const namespace = Array(4).fill("a".repeat(64)).join("/");
const fixture = Buffer.from("final-edited-video-bytes");
const receipt: DownloadReceipt = {
	...identity,
	validation: "verified",
	namespace,
	bucket: "private",
	key: "owner1234/video1234/private/edited/revision1234/7/attempt.mp4",
	versionId: "version-1",
	size: fixture.length,
	sha256: createHash("sha256").update(fixture).digest("hex"),
};

function origin(
	bytes = fixture,
	advertisedSize = bytes.length,
	headerPatch: Record<string, string> = {},
	chunkBytes = 65536,
	writeTimeoutMs?: number,
): OriginClient {
	return {
		prepareRevision: vi.fn(),
		selectFrames: vi.fn(),
		fetchArtifact: vi.fn(),
		streamDownload: async () => {
			let offset = 0;
			let writeTimeout: ReturnType<typeof setTimeout> | undefined;
			return {
				status: 200,
				headers: new Headers({
					"content-length": String(advertisedSize),
					"x-cap-video-id": identity.videoId,
					"x-cap-revision-id": identity.revisionId,
					"x-cap-source-id": identity.sourceId,
					"x-cap-generation": String(identity.generation),
					"x-cap-namespace": namespace,
					...headerPatch,
				}),
				body: new ReadableStream(
					{
						pull(stream) {
							clearTimeout(writeTimeout);
							if (offset >= bytes.length) {
								stream.close();
								return;
							}
							stream.enqueue(bytes.subarray(offset, offset + chunkBytes));
							offset += chunkBytes;
							if (writeTimeoutMs !== undefined && offset < bytes.length)
								writeTimeout = setTimeout(() => {
									stream.error(new Error("OriginWriteTimeout"));
								}, writeTimeoutMs);
						},
						cancel() {
							clearTimeout(writeTimeout);
						},
					},
					{ highWaterMark: 0 },
				),
			};
		},
	};
}

function store(
	options: {
		corrupt?: boolean;
		truncate?: boolean;
		wrongVersion?: boolean;
		putFails?: boolean;
		fullRange?: boolean;
		bodyTruncate?: boolean;
		uploadError?: (command: PutObjectCommand | UploadPartCommand) => unknown;
	} = {},
) {
	const versions = new Map<string, Buffer>();
	const parts: Buffer[] = [];
	const commands: unknown[] = [];
	const send = vi.fn(async (command: unknown) => {
		commands.push(command);
		if (
			command instanceof PutObjectCommand ||
			command instanceof UploadPartCommand
		) {
			const error = options.uploadError?.(command);
			if (error) throw error;
		}
		if (command instanceof CreateMultipartUploadCommand)
			return { UploadId: "upload-1" };
		if (command instanceof UploadPartCommand) {
			parts.push(Buffer.from(command.input.Body as Uint8Array));
			return { ETag: `part-${parts.length}` };
		}
		if (command instanceof AbortMultipartUploadCommand) return {};
		if (
			command instanceof PutObjectCommand ||
			command instanceof CompleteMultipartUploadCommand
		) {
			if (options.putFails) throw new Error("PUT failed");
			const uploaded: Buffer[] = [];
			if (command instanceof PutObjectCommand) {
				if (Buffer.isBuffer(command.input.Body))
					uploaded.push(command.input.Body);
				else {
					for await (const chunk of command.input.Body as Readable)
						uploaded.push(Buffer.from(chunk));
				}
			}
			const bytes = Buffer.concat(
				command instanceof PutObjectCommand ? uploaded : parts,
			);
			versions.set(command.input.Key ?? "", bytes);
			return { VersionId: "version-1" };
		}
		if (command instanceof HeadObjectCommand)
			return {
				ContentLength: fixture.length,
				VersionId: options.wrongVersion ? "wrong" : "version-1",
			};
		if (command instanceof GetObjectCommand) {
			expect(command.input.VersionId).toBe("version-1");
			let bytes = versions.get(command.input.Key ?? "") ?? fixture;
			if (options.corrupt) bytes = Buffer.alloc(bytes.length, 0);
			const fullSize = bytes.length;
			const range =
				command.input.Range && !options.fullRange
					? downloadRange(command.input.Range, bytes.length)
					: null;
			if (range) bytes = bytes.subarray(range.start, range.end + 1);
			const contentLength = bytes.length;
			if (options.truncate || options.bodyTruncate)
				bytes = bytes.subarray(0, bytes.length - 1);
			const body = Readable.from([bytes]);
			return {
				VersionId: options.wrongVersion ? "wrong" : "version-1",
				ContentLength: contentLength,
				ContentRange: range
					? `bytes ${range.start}-${range.end}/${fullSize}`
					: undefined,
				$metadata: { httpStatusCode: range ? 206 : 200 },
				Body: Object.assign(body, {
					transformToWebStream: () => Readable.toWeb(body),
				}),
			};
		}
		throw new Error("Unexpected storage operation");
	});
	return {
		client: { send } as unknown as S3Client,
		versions,
		parts,
		commands,
		send,
	};
}

async function persist(backend = store(), source = origin()) {
	return persistRevisionDownload({
		identity,
		origin: source,
		signal: AbortSignal.timeout(5000),
		bucket: "private",
		client: backend.client,
	});
}

describe("immutable verified edited artifacts", () => {
	it("refuses to spool a multipart MP4 without scratch space for the reserve", async () => {
		vi.mocked(statfs, { partial: true }).mockResolvedValueOnce({
			bavail: (10 * 1024 ** 3) / 4096,
			bsize: 4096,
		});
		const backend = store();
		const bytes = Buffer.alloc(8 * 1024 * 1024 + 1);
		await expect(persist(backend, origin(bytes))).rejects.toMatchObject({
			name: "DownloadScratchSpaceLow",
		});
		expect(statfs).toHaveBeenCalledWith(tmpdir());
		expect(backend.commands).toHaveLength(0);
		expect(mkdtemp).not.toHaveBeenCalled();
		expect(open).not.toHaveBeenCalled();
	});
	it("review2 mezz spool already on disk then a physically safe download", async () => {
		const reserve = 10 * 1024 ** 3;
		const initialFree = reserve + 20 * 1024 ** 2;
		const mezzBytes = Buffer.alloc(9 * 1024 ** 2, 1);
		const downloadBytes = Buffer.alloc(9 * 1024 ** 2, 2);
		vi.mocked(statfs, { partial: true }).mockResolvedValueOnce({
			bavail: initialFree,
			bsize: 1,
		});
		const mezz = store();
		const download = store();
		const client = {
			async send(command: unknown) {
				if (command instanceof CreateMultipartUploadCommand) {
					vi.mocked(statfs, { partial: true }).mockResolvedValueOnce({
						bavail: initialFree - mezzBytes.length,
						bsize: 1,
					});
					await expect(
						persist(download, origin(downloadBytes)),
					).resolves.toMatchObject({
						validation: "verified",
						size: downloadBytes.length,
					});
				}
				return mezz.send(command);
			},
		} as unknown as S3Client;
		await expect(
			persistVerifiedArtifact({
				body: new Blob([new Uint8Array(mezzBytes)]).stream(),
				size: mezzBytes.length,
				key: "private/source/video1234/a1/mezz.mp4",
				contentType: "video/mp4",
				spoolMultipart: true,
				signal: AbortSignal.timeout(5000),
				bucket: "private",
				client,
			}),
		).resolves.toMatchObject({ size: mezzBytes.length });
	});
	it.each([
		{ name: "InternalError", $metadata: { httpStatusCode: 500 } },
		{ name: "ServiceUnavailable" },
		{ name: "UnknownError", $metadata: { httpStatusCode: 502 } },
		{ code: "ECONNRESET" },
		{ name: "AbortError" },
		{ cause: { code: "ECONNRESET" } },
	])("retries only the failed multipart buffer after %j", async (failure) => {
		const bytes = Buffer.alloc(8 * 1024 * 1024 + 123, 7);
		let failed = false;
		const backend = store({
			uploadError: (command) => {
				if (
					command instanceof UploadPartCommand &&
					command.input.PartNumber === 2 &&
					!failed
				) {
					failed = true;
					return failure;
				}
			},
		});
		const result = await persist(backend, origin(bytes));
		expect(result.sha256).toBe(
			createHash("sha256").update(bytes).digest("hex"),
		);
		const uploads = backend.commands.filter(
			(command) => command instanceof UploadPartCommand,
		);
		expect(uploads.map((command) => command.input.PartNumber)).toEqual([
			1, 2, 2,
		]);
		expect(uploads[1]?.input.Body).toBe(uploads[2]?.input.Body);
		expect(
			backend.commands.filter(
				(command) => command instanceof CreateMultipartUploadCommand,
			),
		).toHaveLength(1);
		expect(
			backend.commands.some(
				(command) => command instanceof AbortMultipartUploadCommand,
			),
		).toBe(false);
	});
	it("verifies the entire MP4 when a part failure outlasts the origin write timeout", async () => {
		vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
		try {
			const writeTimeoutMs = 10_000;
			const partBytes = 8 * 1024 * 1024;
			const bytes = Buffer.alloc(partBytes + 123, 7);
			bytes.fill(9, partBytes);
			const source = origin(bytes, bytes.length, {}, 65536, writeTimeoutMs);
			const streamDownload = vi.fn(source.streamDownload);
			const requestDownload = vi.fn();
			let stalled = false;
			const backend = store({
				uploadError: () => {
					if (stalled) return;
					stalled = true;
					vi.advanceTimersByTime(writeTimeoutMs + 1);
					return { $metadata: { httpStatusCode: 503 } };
				},
			});
			const result = await persist(backend, {
				...source,
				streamDownload,
				requestDownload,
			});
			expect(result).toMatchObject({
				validation: "verified",
				versionId: "version-1",
				sha256: createHash("sha256").update(bytes).digest("hex"),
				size: bytes.length,
			});
			expect(backend.versions.size).toBe(1);
			expect(backend.versions.get(result.key)?.equals(bytes)).toBe(true);
			const uploads = backend.commands.filter(
				(command) => command instanceof UploadPartCommand,
			);
			expect(uploads.map((command) => command.input.PartNumber)).toEqual([
				1, 1, 2,
			]);
			expect(
				backend.commands.filter(
					(command) => command instanceof CompleteMultipartUploadCommand,
				),
			).toHaveLength(1);
			expect(streamDownload).toHaveBeenCalledOnce();
			expect(requestDownload).not.toHaveBeenCalled();
		} finally {
			vi.useRealTimers();
		}
	});
	it("replays a bounded small PUT buffer after transient failure", async () => {
		let failed = false;
		const backend = store({
			uploadError: () => {
				if (!failed) {
					failed = true;
					return { name: "InternalError" };
				}
			},
		});
		await persist(backend);
		const puts = backend.commands.filter(
			(command) => command instanceof PutObjectCommand,
		);
		expect(puts).toHaveLength(2);
		expect(Buffer.isBuffer(puts[0]?.input.Body)).toBe(true);
		expect(puts[0]?.input.Body).toBe(puts[1]?.input.Body);
	});
	it.each([408, 429])(
		"retries HTTP %s despite an unknown error name",
		async (status) => {
			let attempts = 0;
			const backend = store({
				uploadError: () =>
					++attempts === 1
						? { name: "SomethingElse", $metadata: { httpStatusCode: status } }
						: undefined,
			});
			expect((await persist(backend)).validation).toBe("verified");
			expect(
				backend.commands.filter(
					(command) => command instanceof PutObjectCommand,
				),
			).toHaveLength(2);
		},
	);
	it.each(["AccessDenied", "InvalidPart"])(
		"does not retry permanent %s and aborts multipart",
		async (name) => {
			let attempts = 0;
			const backend = store({
				uploadError: () =>
					++attempts === 1
						? { name: "InternalError" }
						: { name, $metadata: { httpStatusCode: 403 } },
			});
			await expect(
				persist(backend, origin(Buffer.alloc(8 * 1024 * 1024 + 1))),
			).rejects.toEqual({ name, $metadata: { httpStatusCode: 403 } });
			expect(
				backend.commands.filter(
					(command) => command instanceof UploadPartCommand,
				),
			).toHaveLength(2);
			expect(
				backend.commands.filter(
					(command) => command instanceof AbortMultipartUploadCommand,
				),
			).toHaveLength(1);
		},
	);
	it.each([
		{ name: "AbortError", $metadata: { httpStatusCode: 400 } },
		{ name: "TimeoutError", $metadata: { httpStatusCode: 403 } },
		{ name: "InternalError", $metadata: { httpStatusCode: 400 } },
		{ name: "ServiceUnavailable", $metadata: { httpStatusCode: 403 } },
		{
			$metadata: { httpStatusCode: 403 },
			cause: { code: "ECONNRESET" },
		},
	])("does not retry a permanent HTTP status despite %j", async (failure) => {
		const backend = store({ uploadError: () => failure });
		await expect(persist(backend)).rejects.toEqual(failure);
		expect(
			backend.commands.filter((command) => command instanceof PutObjectCommand),
		).toHaveLength(1);
	});
	it("never retries our own cancellation even when storage reports a transient abort", async () => {
		const controller = new AbortController();
		let attempts = 0;
		const backend = store({
			uploadError: () => {
				if (++attempts === 1) return { name: "InternalError" };
				controller.abort(new Error("owner cancelled"));
				return { name: "AbortError" };
			},
		});
		await expect(
			persistRevisionDownload({
				identity,
				origin: origin(Buffer.alloc(8 * 1024 * 1024 + 1)),
				signal: controller.signal,
				bucket: "private",
				client: backend.client,
			}),
		).rejects.toThrow();
		expect(
			backend.commands.filter(
				(command) => command instanceof UploadPartCommand,
			),
		).toHaveLength(2);
		expect(
			backend.commands.filter(
				(command) => command instanceof AbortMultipartUploadCommand,
			),
		).toHaveLength(1);
	});
	it("bounds transient retries and aborts the upload after exhaustion", async () => {
		const failure = { name: "ServiceUnavailable" };
		const backend = store({ uploadError: () => failure });
		await expect(
			persist(backend, origin(Buffer.alloc(8 * 1024 * 1024 + 1))),
		).rejects.toEqual(failure);
		expect(
			backend.commands.filter(
				(command) => command instanceof UploadPartCommand,
			),
		).toHaveLength(4);
		expect(
			backend.commands.filter(
				(command) => command instanceof AbortMultipartUploadCommand,
			),
		).toHaveLength(1);
	});
	it("cancels during backoff without another storage attempt", async () => {
		const controller = new AbortController();
		const backend = store({
			uploadError: () => {
				setTimeout(() => controller.abort(new Error("owner cancelled")), 10);
				return { name: "InternalError" };
			},
		});
		await expect(
			persistRevisionDownload({
				identity,
				origin: origin(),
				signal: controller.signal,
				bucket: "private",
				client: backend.client,
			}),
		).rejects.toThrow();
		expect(controller.signal.aborted).toBe(true);
		expect(
			backend.commands.filter((command) => command instanceof PutObjectCommand),
		).toHaveLength(1);
	});
	it("uploads bytes and independently hashes a full exact-version GET", async () => {
		const backend = store();
		const actual = await persist(backend);
		expect(actual.sha256).toBe(receipt.sha256);
		expect(actual.size).toBe(fixture.length);
		expect(verifiedDownloadReceipt(actual, identity)).toBe(true);
		expect(
			verifiedDownloadReceipt(actual, { ...identity, videoId: "another" }),
		).toBe(false);
		expect(
			backend.commands.map((command) => (command as object).constructor.name),
		).toEqual(["PutObjectCommand", "GetObjectCommand"]);
	});
	it.each([
		{ corrupt: true },
		{ truncate: true },
		{ wrongVersion: true },
		{ putFails: true },
	])(
		"rejects failed upload/readback %j without deleting any version",
		async (options) => {
			const backend = store(options);
			await expect(persist(backend)).rejects.toThrow();
			expect(
				backend.commands.some((command) =>
					/Delete/.test((command as object).constructor.name),
				),
			).toBe(false);
			if (!options.putFails) expect(backend.versions.size).toBe(1);
		},
	);
	it.each([8 * 1024 * 1024 + 123, 16 * 1024 * 1024, 16 * 1024 * 1024 + 123])(
		"uses bounded multipart buffers and verifies %i bytes across unaligned input chunks",
		async (size) => {
			const bytes = Buffer.alloc(size, 9);
			const backend = store();
			const result = await persist(backend, origin(bytes, size, {}, 65537));
			expect(
				backend.parts.every((part) => part.length <= 8 * 1024 * 1024),
			).toBe(true);
			expect(Buffer.concat(backend.parts).equals(bytes)).toBe(true);
			expect(result.sha256).toBe(
				createHash("sha256").update(bytes).digest("hex"),
			);
			expect(result.size).toBe(bytes.length);
		},
	);
	it("crash retry allocates a different immutable attempt key and preserves the first version", async () => {
		const backend = store();
		const first = await persist(backend);
		const second = await persist(backend);
		expect(first.key).not.toBe(second.key);
		expect(backend.versions.size).toBe(2);
	});
	it.each<Record<string, string>>([
		{ "x-cap-revision-id": "wrong-revision" },
		{ "x-cap-source-id": "wrong-source" },
		{ "x-cap-generation": "6" },
		{ "x-cap-namespace": "invalid" },
	])("rejects origin identity mismatch %j before upload", async (patch) => {
		const backend = store();
		await expect(
			persist(backend, origin(fixture, fixture.length, patch)),
		).rejects.toThrow("DownloadIdentityMismatch");
		expect(backend.commands).toHaveLength(0);
	});
	it("rejects truncated origin transport before completing a PUT", async () => {
		const backend = store();
		await expect(
			persist(backend, origin(fixture, fixture.length + 1)),
		).rejects.toThrow("DownloadLengthMismatch");
		expect(backend.versions.size).toBe(0);
	});
	it("honors cancellation", async () => {
		const controller = new AbortController();
		controller.abort();
		await expect(
			persistRevisionDownload({
				identity,
				origin: origin(),
				signal: controller.signal,
				bucket: "private",
				client: store().client,
			}),
		).rejects.toThrow();
	});
});

describe("exact durable HLS", () => {
	function persistChapters(
		document: unknown,
		chapters: { title: string; start: number }[],
	) {
		const backend = store();
		const artifacts = new Map([
			[
				"playlist.m3u8",
				Buffer.from(
					'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nseg/0.m4s\n#EXT-X-ENDLIST\n',
				),
			],
			["init.mp4", fixture],
			["seg/0.m4s", fixture],
			["captions.vtt", Buffer.from("WEBVTT\n")],
			["chapters.json", Buffer.from(JSON.stringify(document))],
			["thumbnail.jpg", fixture],
		]);
		const result = persistRevisionHls(
			{
				identity,
				origin: {
					...origin(),
					streamArtifact: async ({ name, ...request }) => {
						const bytes = artifacts.get(name);
						const stream = bytes && origin(bytes).streamDownload;
						if (!stream) throw new Error("Missing fixture stream");
						return stream(request);
					},
				},
				signal: AbortSignal.timeout(5000),
				bucket: "private",
				client: backend.client,
				includeHls: { captionsVtt: "WEBVTT\n", chapters, thumbnailSha256: "" },
			},
			namespace,
		);
		return { backend, result };
	}

	it.each([null, 42, true, false, "text", [], [{ title: "Origin", start: 0 }]])(
		"rejects a non-object chapters document %j before chapters upload",
		async (document) => {
			const { backend, result } = persistChapters(document, []);
			await expect(result).rejects.toThrow("HlsChaptersInvalid");
			expect(
				backend.commands.filter(
					(command) => command instanceof PutObjectCommand,
				),
			).toHaveLength(4);
			expect(backend.versions.size).toBe(4);
		},
	);

	it.each([0, 1])(
		"enforces the origin side limit on rewritten chapter bytes, excess=%i",
		async (excess) => {
			const limit = 4 * 1024 * 1024;
			const chapters = [{ title: "Regenerated — intro", start: 0 }];
			const padding = "x".repeat(
				limit +
					excess -
					Buffer.byteLength(JSON.stringify({ padding: "", chapters })),
			);
			const document = { padding, chapters: [] };
			expect(Buffer.byteLength(JSON.stringify(document))).toBeLessThanOrEqual(
				limit,
			);
			const { backend, result } = persistChapters(document, chapters);
			if (excess) {
				await expect(result).rejects.toThrow("HlsChaptersTooLarge");
				expect(
					backend.commands.filter(
						(command) => command instanceof PutObjectCommand,
					),
				).toHaveLength(4);
				expect(backend.versions.size).toBe(4);
			} else {
				const member = (await result).artifacts["chapters.json"];
				expect(member?.size).toBe(limit);
				expect(backend.versions.get(member?.key ?? "")).toEqual(
					Buffer.from(JSON.stringify({ ...document, chapters })),
				);
			}
		},
	);

	it.each(["chapters.json", "captions.vtt", "thumbnail.jpg"])(
		"persists snapshot chapters but rejects other side artifact changes: %s",
		async (changed) => {
			const backend = store();
			const source = origin();
			const document = {
				chapters: [{ title: "Projected", start: 0.3 }],
				durationSeconds: 3,
				metadata: { clock: "output-time" },
			};
			const artifacts = new Map([
				[
					"playlist.m3u8",
					Buffer.from(
						'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nseg/0.m4s\n#EXT-X-ENDLIST\n',
					),
				],
				["init.mp4", fixture],
				["seg/0.m4s", fixture],
				["captions.vtt", Buffer.from("WEBVTT\n")],
				["chapters.json", Buffer.from(JSON.stringify(document))],
				["thumbnail.jpg", fixture],
			]);
			const snapshot = {
				captionsVtt:
					changed === "captions.vtt" ? "WEBVTT\nchanged" : "WEBVTT\n",
				chapters: [
					{ title: "Regenerated — intro", start: 0 },
					{ title: "Next", start: 1.5 },
				],
				thumbnailSha256: createHash("sha256")
					.update(changed === "thumbnail.jpg" ? "changed" : fixture)
					.digest("hex"),
			};
			if (changed !== "chapters.json")
				artifacts.set(
					"chapters.json",
					Buffer.from(
						JSON.stringify({ ...document, chapters: snapshot.chapters }),
					),
				);
			const result = persistRevisionDownload({
				identity,
				origin: {
					...source,
					streamArtifact: async ({ name, ...request }) => {
						const bytes = artifacts.get(name);
						const stream = bytes && origin(bytes).streamDownload;
						if (!stream) throw new Error("Missing fixture stream");
						return stream(request);
					},
				},
				signal: AbortSignal.timeout(5000),
				bucket: "private",
				client: backend.client,
				includeHls: snapshot,
			});
			if (changed !== "chapters.json") {
				await expect(result).rejects.toThrow(
					changed === "captions.vtt"
						? "HlsCaptionsChanged"
						: "HlsThumbnailChanged",
				);
				return;
			}
			const actual = await result;
			expect(verifiedHlsReceipt(actual, identity, snapshot)).toBe(true);
			const member = actual.hls?.artifacts["chapters.json"];
			if (!member) throw new Error("Missing chapters receipt");
			const expected = Buffer.from(
				JSON.stringify({ ...document, chapters: snapshot.chapters }),
			);
			expect(member.namespace).toBe(namespace);
			expect(member.size).toBe(expected.length);
			expect(member.sha256).toBe(
				createHash("sha256").update(expected).digest("hex"),
			);
			expect(backend.versions.get(member.key)).toEqual(expected);
			await expect(
				readDurableHlsArtifact(
					member,
					AbortSignal.timeout(5000),
					backend.client,
				),
			).resolves.toEqual(expected);
		},
	);
	it("persists every playlist member and snapshot side artifact without changing its namespace", async () => {
		const backend = store();
		const source = origin();
		const playlist = Buffer.from(
			'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:1,\nseg/0.m4s\n#EXTINF:2,\nseg/1.m4s\n#EXT-X-ENDLIST\n',
		);
		const artifacts = new Map([
			["playlist.m3u8", playlist],
			["init.mp4", Buffer.from("init-exact")],
			["seg/0.m4s", Buffer.from("segment-zero")],
			["seg/1.m4s", Buffer.from("segment-one")],
			["captions.vtt", Buffer.from("WEBVTT\n")],
			["chapters.json", Buffer.from('{"chapters":[]}\n')],
			["thumbnail.jpg", Buffer.from("thumbnail-exact")],
		]);
		const streamArtifact = vi.fn(async ({ name }: { name: string }) => {
			const bytes = artifacts.get(name);
			if (!bytes) throw new Error("Unexpected member");
			const stream = origin(bytes).streamDownload;
			if (!stream) throw new Error("Missing fixture stream");
			return stream({
				revisionId: identity.revisionId,
				signal: AbortSignal.timeout(5000),
			});
		});
		const input = {
			identity,
			origin: { ...source, streamArtifact },
			signal: AbortSignal.timeout(5000),
			bucket: "private",
			client: backend.client,
			includeHls: {
				captionsVtt: "WEBVTT\n",
				chapters: [],
				thumbnailSha256: "",
			},
		};
		const actual = await persistRevisionDownload(input);
		expect(actual.hls).toBeDefined();
		expect(verifiedHlsReceipt(actual, identity, input.includeHls)).toBe(true);
		expect(
			verifiedHlsReceipt(actual, identity, {
				...input.includeHls,
				captionsVtt: "changed",
			}),
		).toBe(false);
		const reordered = {
			...actual,
			hls: actual.hls
				? {
						...actual.hls,
						snapshot: {
							thumbnailSha256: "",
							chapters: [],
							captionsVtt: "WEBVTT\n",
						},
					}
				: undefined,
		};
		expect(verifiedHlsReceipt(reordered, identity, input.includeHls)).toBe(
			true,
		);
		expect(Object.keys(actual.hls?.artifacts ?? {}).sort()).toEqual(
			[...artifacts.keys()].sort(),
		);
		for (const [name, bytes] of artifacts) {
			const expected =
				name === "chapters.json"
					? Buffer.from(JSON.stringify({ chapters: input.includeHls.chapters }))
					: bytes;
			const member = actual.hls?.artifacts[name];
			expect(member?.namespace).toBe(namespace);
			expect(member?.sha256).toBe(
				createHash("sha256").update(expected).digest("hex"),
			);
			expect(backend.versions.get(member?.key ?? "")).toEqual(expected);
		}
		expect(streamArtifact).toHaveBeenCalledTimes(7);
	});
	it.each([
		'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nhttps://outside.test/original.mp4\n#EXT-X-ENDLIST\n',
		'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nseg/1.m4s\n#EXT-X-ENDLIST\n',
		'#EXTM3U\n#EXT-X-MAP:URI="source.mp4"\nseg/0.m4s\n#EXT-X-ENDLIST\n',
		'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nseg/0.m4s\n',
	])("rejects incomplete or foreign playlist references", (playlist) => {
		expect(() => hlsArtifactNames(playlist)).toThrow("HlsPlaylistInvalid");
	});
	it("bounds the persisted manifest segment count", () => {
		const playlist = `#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n${Array.from({ length: 10001 }, (_, index) => `seg/${index}.m4s\n`).join("")}#EXT-X-ENDLIST\n`;
		expect(() => hlsArtifactNames(playlist)).toThrow("HlsPlaylistInvalid");
	});
	it.each([{ corrupt: true }, { truncate: true }, { wrongVersion: true }])(
		"rejects bad pinned cold bytes %j",
		async (options) => {
			await expect(
				readDurableHlsArtifact(
					receipt,
					AbortSignal.timeout(5000),
					store(options).client,
				),
			).rejects.toThrow();
		},
	);
	it.each(["namespace", "missing", "oversized"])(
		"never completes a manifest after %s artifact failure",
		async (failure) => {
			const backend = store();
			const playlist = Buffer.from(
				'#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\nseg/0.m4s\n#EXT-X-ENDLIST\n',
			);
			const source = origin();
			const streamArtifact = async ({ name }: { name: string }) => {
				const bytes =
					failure === "oversized"
						? Buffer.alloc(1024 * 1024 + 1)
						: name === "playlist.m3u8"
							? playlist
							: fixture;
				const stream = origin(
					bytes,
					bytes.length,
					name === "init.mp4" && failure === "namespace"
						? { "x-cap-namespace": Array(4).fill("b".repeat(64)).join("/") }
						: {},
				).streamDownload;
				if (!stream) throw new Error("Missing fixture stream");
				const response = await stream({
					revisionId: identity.revisionId,
					signal: AbortSignal.timeout(5000),
				});
				return {
					...response,
					status: name === "init.mp4" && failure === "missing" ? 404 : 200,
				};
			};
			await expect(
				persistRevisionDownload({
					identity,
					origin: { ...source, streamArtifact },
					signal: AbortSignal.timeout(5000),
					bucket: "private",
					client: backend.client,
					includeHls: { captionsVtt: "", chapters: [], thumbnailSha256: "" },
				}),
			).rejects.toThrow(
				failure === "oversized"
					? "HlsBodyTooLarge"
					: "DownloadIdentityMismatch",
			);
			expect(backend.versions.size).toBe(failure === "oversized" ? 1 : 2);
			expect(
				backend.commands.some((command) =>
					/Delete/.test((command as object).constructor.name),
				),
			).toBe(false);
		},
	);
	it("returns native-equal cold bytes from the exact pinned version", async () => {
		const bytes = await readDurableHlsArtifact(
			receipt,
			AbortSignal.timeout(5000),
			store().client,
		);
		expect(bytes.equals(fixture)).toBe(true);
	});
});

describe("version-pinned private byte delivery", () => {
	it("streams GET and sanitizes attachment name without exposing storage identifiers", async () => {
		const response = await streamDurableDownload({
			receipt,
			request: new Request("https://cap.test/edited"),
			filename: 'name"\r\nunsafe',
			client: store().client,
		});
		expect(response.status).toBe(200);
		expect(Buffer.from(await response.arrayBuffer())).toEqual(fixture);
		expect(response.headers.get("cache-control")).toBe("private, no-store");
		expect(response.headers.get("content-disposition")).toBe(
			'attachment; filename="name___unsafe.mp4"',
		);
		expect([...response.headers.values()].join(" ")).not.toContain(receipt.key);
	});
	it("HEAD reads only the pinned version metadata", async () => {
		const backend = store();
		const response = await streamDurableDownload({
			receipt,
			request: new Request("https://cap.test/edited", { method: "HEAD" }),
			filename: "video",
			client: backend.client,
		});
		expect(response.status).toBe(200);
		expect(response.body).toBeNull();
		expect(backend.commands).toHaveLength(1);
		expect(backend.commands[0]).toBeInstanceOf(HeadObjectCommand);
	});
	it("preserves206 and exact bytes for bounded/open-ended ranges", async () => {
		for (const range of ["bytes=2-5", "bytes=2-"]) {
			const response = await streamDurableDownload({
				receipt,
				request: new Request("https://cap.test/edited", { headers: { range } }),
				filename: "video",
				client: store().client,
			});
			expect(response.status).toBe(206);
			const parsed = downloadRange(range, fixture.length);
			if (!parsed) throw new Error("Invalid test range");
			expect(Buffer.from(await response.arrayBuffer())).toEqual(
				fixture.subarray(parsed.start, parsed.end + 1),
			);
		}
	});
	it.each(["bytes=999-", "bytes=-4", "bytes=0-1,4-8", "bytes=4-2", "invalid"])(
		"returns416 for unsupported/out-of-bounds %s before contacting storage",
		async (range) => {
			const backend = store();
			const response = await streamDurableDownload({
				receipt,
				request: new Request("https://cap.test/edited", { headers: { range } }),
				filename: "video",
				client: backend.client,
			});
			expect(response.status).toBe(416);
			expect(response.headers.get("content-range")).toBe(
				`bytes */${fixture.length}`,
			);
			expect(backend.commands).toHaveLength(0);
		},
	);
	it("never mislabels an ignored range/full upstream response206", async () => {
		await expect(
			streamDurableDownload({
				receipt,
				request: new Request("https://cap.test/edited", {
					headers: { range: "bytes=2-5" },
				}),
				filename: "video",
				client: store({ fullRange: true }).client,
			}),
		).rejects.toThrow("DownloadResponseMismatch");
	});
	it("fails the body stream on truncation", async () => {
		const response = await streamDurableDownload({
			receipt,
			request: new Request("https://cap.test/edited"),
			filename: "video",
			client: store({ bodyTruncate: true }).client,
		});
		await expect(response.arrayBuffer()).rejects.toThrow(
			"DownloadResponseTruncated",
		);
	});
});
