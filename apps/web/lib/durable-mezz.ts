import { createHash, randomUUID } from "node:crypto";
import {
	AbortMultipartUploadCommand,
	CompleteMultipartUploadCommand,
	CreateMultipartUploadCommand,
	PutObjectCommand,
	UploadPartCommand,
} from "@aws-sdk/client-s3";
import type { db } from "@cap/database";
import { serverEnv } from "@cap/env";
import { and, asc, eq, gt, isNotNull, sql } from "drizzle-orm";
import { runtimeS3Client } from "@/lib/instant-finish-source-relocate";
import {
	DOWNLOAD_TRANSFER_MAX_MS,
	type DownloadReceipt,
	PART_BYTES,
	retryDownloadUpload,
	verifyArtifactReadback,
} from "@/lib/revision-download-artifact";
import { downloadFailureClass } from "@/lib/revision-download-job";
import type { OriginClient } from "@/lib/revision-publication-origin";
import { sourceObject } from "../../../packages/database/schema";

export const DURABLE_MEZZ_FILES = [
	"mezz.mp4",
	"mezz.source-bind.json",
	"mezz.prep.json",
	"mezz.keyframes.json",
	"mezz.frames.json",
] as const;
const SHA = /^[a-f0-9]{64}$/;
const PASS_LIMIT = 2;
const SCAN_LIMIT = 32;
const LEASE_MS = DOWNLOAD_TRANSFER_MAX_MS + 120_000;
const RETRY_MIN_MS = 30_000;
const RETRY_MAX_MS = 60 * 60 * 1000;

type Database = ReturnType<typeof db>;
type Source = typeof sourceObject.$inferSelect;
type Candidate = Pick<
	Source,
	"videoId" | "liveKey" | "sha256" | "a1Digest" | "durableMezz"
>;
type Prepared = Candidate & { a1Digest: string };
type Artifact = Pick<
	DownloadReceipt,
	"bucket" | "key" | "versionId" | "sha256" | "size"
>;
type Receipt = {
	validation: "verified";
	sha256: string;
	a1Digest: string;
	files: Record<(typeof DURABLE_MEZZ_FILES)[number], Artifact>;
};
type Retry = {
	attempts: number;
	notBeforeMs: number;
	originUnavailable: boolean;
};

class OriginMezzBackoff extends Error {
	constructor(readonly retryAfterMs?: number) {
		super();
	}
}

class OriginMezzSidecarMismatch extends Error {
	override name = "OriginMezzSidecarMismatch";
}

class DurableMezzLeaseLost extends Error {
	override name = "DurableMezzLeaseLost";
}

function retryDelay(attempts: number) {
	return Math.min(RETRY_MAX_MS, RETRY_MIN_MS * 2 ** (attempts - 1));
}

function validateMezzBinding(bytes: Buffer, source: Prepared, isPrep: boolean) {
	const record = JSON.parse(bytes.toString("utf8")) as {
		mezz_sha256?: unknown;
		source_sha256?: unknown;
		index_sha256?: unknown;
	} | null;
	if (record?.mezz_sha256 !== source.a1Digest)
		throw new OriginMezzSidecarMismatch();
	if (isPrep) {
		if (
			typeof record.index_sha256 !== "string" ||
			!SHA.test(record.index_sha256)
		)
			throw new OriginMezzSidecarMismatch();
		return record.index_sha256;
	}
	if (record.source_sha256 !== source.sha256)
		throw new OriginMezzSidecarMismatch();
}

function keyFor(source: Prepared, name: string) {
	return `private/source/${source.videoId}/a1/${source.a1Digest}/${name}`;
}

function sameSource(state: Record<string, unknown> | null, source: Prepared) {
	return state?.sha256 === source.sha256 && state?.a1Digest === source.a1Digest;
}

export function verifiedDurableMezz(source: Prepared): Receipt | undefined {
	const state = source.durableMezz as Partial<Receipt> | null;
	if (
		!sameSource(state, source) ||
		state?.validation !== "verified" ||
		!state.files ||
		Object.keys(state.files).length !== DURABLE_MEZZ_FILES.length ||
		!DURABLE_MEZZ_FILES.every((name) => {
			const file = state.files?.[name];
			return (
				file &&
				file.key === keyFor(source, name) &&
				typeof file.bucket === "string" &&
				file.bucket.length > 0 &&
				typeof file.versionId === "string" &&
				file.versionId.length > 0 &&
				file.versionId !== "null" &&
				typeof file.sha256 === "string" &&
				SHA.test(file.sha256) &&
				(name !== "mezz.mp4" || file.sha256 === source.a1Digest) &&
				Number.isSafeInteger(file.size) &&
				file.size > 0
			);
		})
	)
		return;
	return state as Receipt;
}

function eligible(source: Candidate, now: number): source is Prepared {
	if (
		!source.a1Digest ||
		!SHA.test(source.a1Digest) ||
		!SHA.test(source.sha256) ||
		!/^[A-Za-z0-9_-]{8,64}$/.test(source.videoId)
	)
		return false;
	const prepared = { ...source, a1Digest: source.a1Digest };
	if (verifiedDurableMezz(prepared)) return false;
	const state = prepared.durableMezz;
	return (
		!sameSource(state, prepared) ||
		!state ||
		((typeof state.notBeforeMs !== "number" || state.notBeforeMs <= now) &&
			(typeof state.leaseUntilMs !== "number" || state.leaseUntilMs <= now))
	);
}

const projection = {
	videoId: sourceObject.videoId,
	liveKey: sourceObject.liveKey,
	sha256: sourceObject.sha256,
	a1Digest: sourceObject.a1Digest,
	durableMezz: sourceObject.durableMezz,
};

function identityOf(source: Prepared) {
	return { sha256: source.sha256, a1Digest: source.a1Digest };
}

async function claim(database: Database, videoId: Candidate["videoId"]) {
	return database.transaction(async (tx) => {
		const [source] = await tx
			.select(projection)
			.from(sourceObject)
			.where(eq(sourceObject.videoId, videoId))
			.for("update", { skipLocked: true });
		const now = Date.now();
		if (!source || !eligible(source, now)) return;
		const state = source.durableMezz;
		const retry: Retry = {
			attempts:
				sameSource(state, source) && typeof state?.attempts === "number"
					? state.attempts
					: 0,
			notBeforeMs: 0,
			originUnavailable:
				sameSource(state, source) && state?.originUnavailable === true,
		};
		const token = randomUUID();
		await tx
			.update(sourceObject)
			.set({
				durableMezz: {
					...identityOf(source),
					...retry,
					leaseToken: token,
					leaseUntilMs: now + LEASE_MS,
				},
			})
			.where(eq(sourceObject.videoId, videoId));
		return { source, token, retry };
	});
}

type Claimed = NonNullable<Awaited<ReturnType<typeof claim>>>;

function leaseCondition({ source, token }: Claimed) {
	return and(
		eq(sourceObject.videoId, source.videoId),
		sql`BINARY ${sourceObject.sha256} = BINARY ${source.sha256}`,
		sql`BINARY ${sourceObject.a1Digest} = BINARY ${source.a1Digest}`,
		sql`JSON_UNQUOTE(JSON_EXTRACT(${sourceObject.durableMezz}, '$.leaseToken')) = ${token}`,
		sql`CAST(JSON_UNQUOTE(JSON_EXTRACT(${sourceObject.durableMezz}, '$.leaseUntilMs')) AS UNSIGNED) > UNIX_TIMESTAMP(CURRENT_TIMESTAMP(3)) * 1000`,
	);
}

async function finish(
	database: Database,
	claimed: Claimed,
	state: Record<string, unknown>,
) {
	await database
		.update(sourceObject)
		.set({ durableMezz: { ...identityOf(claimed.source), ...state } })
		.where(leaseCondition(claimed));
}

async function persistMezzFile({
	body,
	size,
	key,
	name,
	expectedSha256,
	validateInline,
	checkLease,
	signal,
}: {
	body: ReadableStream<Uint8Array>;
	size: number;
	key: string;
	name: (typeof DURABLE_MEZZ_FILES)[number];
	expectedSha256?: string;
	validateInline?: (bytes: Buffer) => void;
	checkLease: () => Promise<void>;
	signal: AbortSignal;
}): Promise<Artifact> {
	if (
		!Number.isSafeInteger(size) ||
		size <= 0 ||
		size > PART_BYTES * 10_000 ||
		(validateInline && size > PART_BYTES)
	)
		throw new Error("DownloadLengthMismatch");
	const client = runtimeS3Client();
	const bucket = serverEnv().CAP_AWS_BUCKET;
	const object = { Bucket: bucket, Key: key };
	const isVideo = name === "mezz.mp4";
	const ContentType = isVideo ? "video/mp4" : "application/json";
	const options = { abortSignal: signal };
	const part = Buffer.alloc(Math.min(size, PART_BYTES));
	const parts: { ETag: string; PartNumber: number }[] = [];
	let uploadId: string | undefined;

	function retryUpload<T>(upload: () => Promise<T>) {
		return retryDownloadUpload(async () => {
			await checkLease();
			return upload();
		}, signal);
	}

	async function uploadPart(bytes: Buffer) {
		if (!uploadId) {
			await checkLease();
			uploadId = (
				await client.send(
					new CreateMultipartUploadCommand({ ...object, ContentType }),
					options,
				)
			).UploadId;
			if (!uploadId) throw new Error("DownloadMultipartIdentityMissing");
		}
		const PartNumber = parts.length + 1;
		const { ETag } = await retryUpload(() =>
			client.send(
				new UploadPartCommand({
					...object,
					UploadId: uploadId,
					PartNumber,
					Body: bytes,
					ContentLength: bytes.length,
				}),
				options,
			),
		);
		if (!ETag) throw new Error("DownloadPartReceiptMissing");
		parts.push({ ETag, PartNumber });
	}

	const reader = body.getReader();
	const cancelOrigin = () => {
		void reader.cancel(signal.reason).catch(() => {});
	};
	signal.addEventListener("abort", cancelOrigin, { once: true });
	let versionId: string | undefined;
	let sha256: string;
	try {
		const hash = createHash("sha256");
		let remaining = size;
		let used = 0;
		for (;;) {
			signal.throwIfAborted();
			const { done, value } = await reader.read();
			signal.throwIfAborted();
			if (done) break;
			if (value.byteLength > remaining)
				throw new Error("DownloadLengthMismatch");
			hash.update(value);
			let offset = 0;
			while (offset < value.byteLength) {
				const copied = Math.min(part.length - used, value.byteLength - offset);
				part.set(value.subarray(offset, offset + copied), used);
				offset += copied;
				used += copied;
				remaining -= copied;
				if (used === part.length && remaining > 0) {
					await uploadPart(part);
					used = 0;
				}
			}
		}
		if (remaining !== 0) throw new Error("DownloadLengthMismatch");
		sha256 = hash.digest("hex");
		if (expectedSha256 !== undefined && sha256 !== expectedSha256)
			throw new Error("DownloadChecksumMismatch");
		const bytes = part.subarray(0, used);
		validateInline?.(bytes);
		if (isVideo || uploadId) {
			await uploadPart(bytes);
			await checkLease();
			const completed = await client.send(
				new CompleteMultipartUploadCommand({
					...object,
					UploadId: uploadId,
					MultipartUpload: { Parts: parts },
				}),
				options,
			);
			versionId = completed.VersionId;
			uploadId = undefined;
		} else {
			const uploaded = await retryUpload(() =>
				client.send(
					new PutObjectCommand({
						...object,
						Body: bytes,
						ContentLength: size,
						ContentType,
					}),
					options,
				),
			);
			versionId = uploaded.VersionId;
		}
	} finally {
		signal.removeEventListener("abort", cancelOrigin);
		await reader.cancel().catch(() => {});
		reader.releaseLock();
		if (uploadId)
			await client
				.send(
					new AbortMultipartUploadCommand({ ...object, UploadId: uploadId }),
					{ abortSignal: AbortSignal.timeout(10_000) },
				)
				.catch(() => {});
	}
	if (!versionId || versionId === "null")
		throw new Error("DownloadVersionMissing");
	const artifact = { bucket, key, versionId, sha256, size };
	await verifyArtifactReadback(client, artifact, signal);
	signal.throwIfAborted();
	return artifact;
}

async function persistMezz(
	database: Database,
	claimed: Claimed,
	origin: OriginClient,
) {
	if (!origin.streamSourceMezz) throw new Error("OriginMezzStreamUnavailable");
	const { source } = claimed;
	const transfer = new AbortController();
	const signal = AbortSignal.any([
		transfer.signal,
		AbortSignal.timeout(DOWNLOAD_TRANSFER_MAX_MS),
		...(origin.signal ? [origin.signal] : []),
	]);
	const condition = leaseCondition(claimed);
	async function checkLease() {
		signal.throwIfAborted();
		const [active] = await database
			.select({ videoId: sourceObject.videoId })
			.from(sourceObject)
			.where(condition)
			.limit(1);
		if (!active) transfer.abort(new DurableMezzLeaseLost());
		signal.throwIfAborted();
	}

	const files: Receipt["files"] = {} as Receipt["files"];
	let snapshot: string | null = null;
	let indexSha256: string | undefined;
	for (const name of DURABLE_MEZZ_FILES) {
		const response = await origin.streamSourceMezz({
			videoId: source.videoId,
			sourceKey: source.liveKey,
			...identityOf(source),
			name,
			signal,
		});
		const body = response.body;
		try {
			if (
				response.status === 405 ||
				(response.status === 404 &&
					response.headers.get("x-cap-mezz-route") !== "1")
			)
				throw new OriginMezzBackoff();
			const retryAfter = response.headers.get("retry-after");
			if (response.status === 503 && retryAfter !== null) {
				const seconds = Number(retryAfter);
				const delay = Number.isFinite(seconds)
					? seconds * 1000
					: Date.parse(retryAfter) - Date.now();
				throw new OriginMezzBackoff(
					Math.min(RETRY_MAX_MS, Math.max(1000, delay || 1000)),
				);
			}
			if (response.status === 404 || response.status === 409)
				throw new Error("OriginMezzUnavailable");
			if (response.status !== 200 || !body)
				throw new Error("OriginMezzStreamUnavailable");
			const received = response.headers.get("x-cap-mezz-snapshot") ?? "";
			if (!SHA.test(received) || (snapshot && snapshot !== received))
				throw new Error("OriginMezzSnapshotMismatch");
			snapshot = received;
			files[name] = await persistMezzFile({
				body,
				size: Number(response.headers.get("content-length")),
				key: keyFor(source, name),
				name,
				expectedSha256:
					name === "mezz.mp4"
						? source.a1Digest
						: name === "mezz.keyframes.json"
							? indexSha256
							: undefined,
				validateInline:
					name === "mezz.prep.json"
						? (bytes) => {
								indexSha256 = validateMezzBinding(bytes, source, true);
							}
						: name === "mezz.source-bind.json"
							? (bytes) => validateMezzBinding(bytes, source, false)
							: undefined,
				checkLease,
				signal,
			});
		} finally {
			await body?.cancel().catch(() => {});
		}
	}
	return {
		validation: "verified",
		...identityOf(source),
		files,
	} satisfies Receipt;
}

export function createDurableMezzSweep(
	database: Database,
	origin: OriginClient,
) {
	let cursor: Candidate["videoId"] | undefined;
	let inFlight: Promise<void> | undefined;
	let originNotBeforeMs = 0;
	let routeFailures = 0;

	async function drain() {
		if (Date.now() < originNotBeforeMs) return;
		const candidates = await database
			.select(projection)
			.from(sourceObject)
			.where(
				and(
					isNotNull(sourceObject.a1Digest),
					cursor ? gt(sourceObject.videoId, cursor) : undefined,
				),
			)
			.orderBy(asc(sourceObject.videoId))
			.limit(SCAN_LIMIT);
		let claimedCount = 0;
		for (const candidate of candidates) {
			const previousCursor = cursor;
			cursor = candidate.videoId;
			if (eligible(candidate, Date.now())) {
				const claimed = await claim(database, candidate.videoId);
				if (claimed) {
					const { source, retry } = claimed;
					try {
						await finish(
							database,
							claimed,
							await persistMezz(database, claimed, origin),
						);
						routeFailures = 0;
					} catch (error) {
						if (error instanceof OriginMezzBackoff) {
							if (error.retryAfterMs === undefined) {
								if (routeFailures === 0)
									console.error("cap-durable-mezz-route-unavailable");
								routeFailures = Math.min(routeFailures + 1, 8);
							}
							originNotBeforeMs =
								Date.now() + (error.retryAfterMs ?? retryDelay(routeFailures));
							cursor = previousCursor;
							await finish(database, claimed, retry);
							return;
						}
						const reason = downloadFailureClass(error);
						const missing = reason === "OriginMezzUnavailable";
						if (missing) routeFailures = 0;
						const attempts = Math.min(retry.attempts + 1, 8);
						if (!missing || !retry.originUnavailable)
							console.error("cap-durable-mezz-failed", source.videoId, reason);
						await finish(database, claimed, {
							attempts,
							notBeforeMs: Date.now() + retryDelay(attempts),
							originUnavailable: missing || retry.originUnavailable,
						});
					}
					claimedCount++;
				}
			}
			if (claimedCount === PASS_LIMIT) return;
		}
		if (candidates.length < SCAN_LIMIT) cursor = undefined;
	}

	return () => {
		inFlight ??= drain()
			.catch((error: unknown) => {
				console.error(
					"cap-durable-mezz-sweep-failed",
					downloadFailureClass(error),
				);
			})
			.finally(() => {
				inFlight = undefined;
			});
		return inFlight;
	};
}
