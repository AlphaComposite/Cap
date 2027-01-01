import { createHash, randomUUID } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { basename, dirname } from "node:path";
import { db } from "@cap/database";
import { serverEnv } from "@cap/env";
import type { AiGenerationLanguage } from "@cap/web-domain";
import { sql } from "drizzle-orm";
import { FatalError, RetryableError } from "workflow";
import { z } from "zod";
import { isTransientHttpStatus } from "@/lib/http-status";
import { speakerLabelTempAudioKey } from "@/lib/transcribe-source";

export const SPEAKER_LABEL_JOB = "speaker-label-submit";
const LEGACY_TRANSCRIPT_JOB = "legacy-transcript-submit";
export const SPEAKER_LABEL_DEADLINE_MS = 20 * 60 * 1000;
export const SPEAKER_LABEL_COMPLETED_SOURCE_TYPE = "webMP4";

const bindingSchema = z.object({
	videoId: z.string().min(1),
	ownerId: z.string().min(1),
	bucket: z.string().nullable(),
	storageIntegrationId: z.string().nullable(),
	sourceKey: z.string().min(1),
	sourceSha256: z.string().regex(/^[a-f0-9]{64}$/),
});
const audioSchema = bindingSchema.extend({
	sha256: z.string().regex(/^[a-f0-9]{64}$/),
	bytes: z.number().int().positive(),
	durationSeconds: z.number().finite().positive(),
	objectKey: z.string().min(1).optional(),
});
const opaqueHandle = z
	.string()
	.max(8192)
	.refine((value) => value.trim().length > 0);
const transcriptIdSchema = opaqueHandle.refine(
	(value) => value !== "." && value !== "..",
);
const httpSchema = z.object({
	audio: audioSchema,
	uploadSpent: z.literal(true),
	uploadHandle: opaqueHandle.optional(),
	submitSpent: z.literal(true).optional(),
});
const submitSchema = bindingSchema.extend({
	token: z.string().uuid(),
	adopted: z.literal(true).optional(),
	language: z.string().min(1),
	deadlineMs: z.number().finite().positive(),
	http: httpSchema.optional(),
});
const claimSchema = z.discriminatedUnion("state", [
	submitSchema.extend({
		state: z.literal("submitting"),
		transcriptId: z.undefined(),
	}),
	submitSchema.extend({
		state: z.literal("accepted"),
		transcriptId: transcriptIdSchema,
	}),
]);
const reservationSchema = bindingSchema
	.omit({ sourceKey: true, sourceSha256: true })
	.extend({
		state: z.literal("reserved"),
		token: z.string().uuid(),
		adopted: z.literal(true).optional(),
		language: z.string().min(1),
		transcriptId: z.undefined(),
		audio: audioSchema.optional(),
	});
const durableSchema = z.union([claimSchema, reservationSchema]);
export type SpeakerLabelSource = z.infer<typeof bindingSchema>;
export type SpeakerLabelClaim = z.infer<typeof claimSchema>;
type SpeakerLabelReservation = z.infer<typeof reservationSchema>;
type Executor = Pick<ReturnType<typeof db>, "execute">;

function rows(result: unknown): Record<string, unknown>[] {
	if (!Array.isArray(result) || !Array.isArray(result[0])) {
		throw new FatalError("Speaker-label durable state unavailable");
	}
	return result[0];
}

async function lockRecording(videoId: string, executor: Executor) {
	const found = rows(
		await executor.execute(sql`
		SELECT id, transcriptionStatus, ownerId, bucket, storageIntegrationId
		FROM videos WHERE id = ${videoId} FOR UPDATE
	`),
	);
	if (
		found.length !== 1 ||
		found[0]?.id !== videoId ||
		(found[0].transcriptionStatus !== null &&
			typeof found[0].transcriptionStatus !== "string")
	) {
		throw new FatalError("Speaker-label recording requires reconciliation");
	}
	return found[0];
}

export async function hasLegacyTranscriptAdmission(
	videoId: string,
	executor: Executor = db(),
) {
	return (
		rows(
			await executor.execute(sql`
		SELECT payload FROM outbox
		WHERE videoId = ${videoId} AND job = ${LEGACY_TRANSCRIPT_JOB}
		FOR UPDATE
	`),
		).length > 0
	);
}

function requireOneWrite(result: unknown) {
	if (!Array.isArray(result) || result[0]?.affectedRows !== 1) {
		throw new FatalError("Speaker-label durable write requires reconciliation");
	}
}

function speakerLabelSelection() {
	const {
		CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY: startup,
		CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY_FILE: file,
	} = serverEnv();
	if (!file) return startup;
	if (startup) throw new FatalError("Conflicting speaker-label selectors");
	let selection: string;
	try {
		selection = readFileSync(file, "utf8");
	} catch (error) {
		if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
			throw new FatalError("Cannot read speaker-label selector");
		}
		try {
			// Only a missing entry in a readable directory means unbound.
			if (!readdirSync(dirname(file)).includes(basename(file))) {
				return undefined;
			}
			selection = readFileSync(file, "utf8");
		} catch {
			throw new FatalError("Cannot read speaker-label selector");
		}
	}
	if (!/^[0-9a-z]{15}\/[0-9a-z]{15}\/[0-9]{13}$/.test(selection)) {
		throw new FatalError("Invalid speaker-label selector");
	}
	return selection;
}

export function isSpeakerLabelCompletedSource(source: {
	sourceType?: unknown;
	liveTranscript?: unknown;
	edited?: unknown;
}): boolean {
	return (
		source.sourceType === SPEAKER_LABEL_COMPLETED_SOURCE_TYPE &&
		source.liveTranscript == null &&
		Number(source.edited ?? 0) === 0
	);
}

export function isSpeakerLabelCanary(video: {
	id: string;
	ownerId: string;
	createdAt: Date;
	source?: { type?: string } | null;
	metadata?: { liveTranscript?: unknown } | null;
	edited?: unknown;
}): boolean {
	const completed = isSpeakerLabelCompletedSource({
		sourceType: video.source?.type,
		liveTranscript: video.metadata?.liveTranscript,
		edited: video.edited,
	});
	const labelsSince = serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS_SINCE;
	if (
		labelsSince &&
		video.createdAt.getTime() >= Number(labelsSince) &&
		completed
	)
		return true;
	const selection = speakerLabelSelection();
	if (!selection) return false;
	const [ownerId, videoId, since] = selection.split("/");
	return (
		ownerId === video.ownerId &&
		videoId === video.id &&
		Number(since) >= Date.now() - 60 * 60 * 1000 &&
		video.createdAt.getTime() >= Number(since) &&
		video.createdAt.getTime() <= Date.now() &&
		completed
	);
}

export async function loadSpeakerLabelClaim(
	videoId: string,
	executor: Executor = db(),
): Promise<SpeakerLabelClaim | SpeakerLabelReservation | null> {
	const found = rows(
		await executor.execute(sql`
		SELECT payload FROM outbox
		WHERE videoId = ${videoId} AND job = ${SPEAKER_LABEL_JOB}
		FOR UPDATE
	`),
	);
	if (!found.length) return null;
	const parsed = durableSchema.safeParse(found[0]?.payload);
	if (
		found.length !== 1 ||
		!parsed.success ||
		parsed.data.videoId !== videoId
	) {
		throw new FatalError("Speaker-label claim requires reconciliation");
	}
	return parsed.data;
}

const SPEAKER_LABEL_RESERVATION_HOLD_S = 2 * 60 * 60;
const SPEAKER_LABEL_SAVE_GRACE_MS = 30 * 60 * 1000;
export const SPEAKER_LABEL_EDIT_HOLD =
	"The speaker-labeled transcript is still processing. Try saving again in a minute.";

// Call under the recording row lock. Preparing a labeled job rejects edited sources, so an edit
// committed before AssemblyAI accepts the job would fail that transcript: edits wait instead.
export async function speakerLabelHoldsEdits(
	videoId: string,
	transcriptionStatus: string | null,
	executor: Executor,
) {
	if (transcriptionStatus !== "PROCESSING") return false;
	const claim = await loadSpeakerLabelClaim(videoId, executor);
	if (claim === null) return false;
	// Polling and saving re-check the source too, so an accepted job holds until it completes. Submitting
	// and accepted jobs end at their deadline (it starts after preparation; polling stops there).
	// ponytail: saving can start just before the deadline, so the hold runs 30 min past it.
	if (claim.state !== "reserved")
		return Date.now() < claim.deadlineMs + SPEAKER_LABEL_SAVE_GRACE_MS;
	// Expire the edit hold even if a run is still waiting for its preserved source.
	const [row] = rows(
		await executor.execute(sql`
		SELECT createdAt >= NOW(3) - INTERVAL ${SPEAKER_LABEL_RESERVATION_HOLD_S} SECOND AS live
		FROM outbox WHERE videoId = ${videoId} AND job = ${SPEAKER_LABEL_JOB}
	`),
	);
	return Number(row?.live) === 1;
}

export async function loadSpeakerLabelSource(
	videoId: string,
	ownerId: string,
	executor: Executor = db(),
): Promise<SpeakerLabelSource> {
	const source = await findSpeakerLabelSource(videoId, ownerId, executor);
	if (!source) {
		throw new RetryableError("Speaker-label preserved source is not ready", {
			retryAfter: "5 seconds",
		});
	}
	return source;
}

export async function findSpeakerLabelSource(
	videoId: string,
	ownerId: string,
	executor: Executor,
	expectedStorage?: Pick<SpeakerLabelSource, "bucket" | "storageIntegrationId">,
): Promise<SpeakerLabelSource | null> {
	const found = rows(
		await executor.execute(sql`
		SELECT v.id AS videoId, v.ownerId, v.bucket, v.storageIntegrationId, v.transcriptionStatus,
			s.liveKey AS sourceKey, s.sha256 AS sourceSha256,
			JSON_UNQUOTE(JSON_EXTRACT(v.source, '$.type')) AS sourceType,
			u.phase AS uploadPhase,
			JSON_EXTRACT(v.metadata, '$.liveTranscript') AS liveTranscript,
			EXISTS(SELECT 1 FROM video_edits e WHERE e.videoId = v.id) AS edited
		FROM videos v
		LEFT JOIN source_object s ON s.videoId = v.id
		LEFT JOIN video_uploads u ON u.video_id = v.id
		WHERE v.id = ${videoId} AND v.ownerId = ${ownerId}
	`),
	);
	if (found.length !== 1) {
		throw new FatalError("Speaker-label source requires reconciliation");
	}
	const source = found[0];
	if (source?.transcriptionStatus === "COMPLETE") {
		throw new FatalError("Speaker-label transcription already completed");
	}
	if (
		source == null ||
		!isSpeakerLabelCompletedSource({
			sourceType: source.sourceType,
			liveTranscript: source.liveTranscript,
			edited: source.edited,
		})
	) {
		throw new FatalError("Speaker-label completed original source unavailable");
	}
	if (
		expectedStorage &&
		(source.bucket !== expectedStorage.bucket ||
			source.storageIntegrationId !== expectedStorage.storageIntegrationId)
	) {
		throw new FatalError("Speaker-label recording storage changed");
	}
	const parsed = bindingSchema.safeParse(source);
	if (
		!parsed.success ||
		!parsed.data.sourceKey.startsWith(`private/source/${videoId}/`) ||
		(source.uploadPhase != null && source.uploadPhase !== "complete")
	) {
		return null;
	}
	return parsed.data;
}

function sameSource(left: SpeakerLabelSource, right: SpeakerLabelSource) {
	return Object.keys(bindingSchema.shape).every(
		(key) =>
			left[key as keyof SpeakerLabelSource] ===
			right[key as keyof SpeakerLabelSource],
	);
}

export async function reserveSpeakerLabelRecording(
	video: {
		id: string;
		ownerId: string;
		bucket?: string | null;
		storageIntegrationId?: string | null;
	},
	language: AiGenerationLanguage,
	completedOnly = false,
) {
	return db().transaction(async (tx) => {
		// Outbox has no unique job key; every claimant locks the same parent first.
		const current = await lockRecording(video.id, tx);
		const existing = await loadSpeakerLabelClaim(video.id, tx);
		if (await hasLegacyTranscriptAdmission(video.id, tx)) {
			throw new FatalError(
				"Legacy transcription holds this recording; no label admission",
			);
		}
		if (
			(existing?.state === "accepted" || existing?.state === "reserved") &&
			(existing.ownerId !== current.ownerId ||
				existing.bucket !== current.bucket ||
				existing.storageIntegrationId !== current.storageIntegrationId ||
				existing.ownerId !== video.ownerId ||
				existing.bucket !== (video.bucket ?? null) ||
				existing.storageIntegrationId !== (video.storageIntegrationId ?? null))
		) {
			throw new FatalError("Speaker-label recording storage changed");
		}
		if (current.transcriptionStatus === "COMPLETE") {
			if (existing?.state !== "accepted") {
				throw new FatalError(
					"Speaker-label canary cannot backfill an existing transcript",
				);
			}
			return { claim: existing, completed: true };
		}
		if (completedOnly) {
			throw new FatalError(
				"Speaker-label claim holds this recording; reconciliation required",
			);
		}
		if (
			existing &&
			existing.state !== "accepted" &&
			existing.state !== "reserved"
		) {
			throw new FatalError(
				"Speaker-labeled submission outcome unknown; do not resubmit",
			);
		}
		if (current.transcriptionStatus !== "PROCESSING") {
			requireOneWrite(
				await tx.execute(sql`
				UPDATE videos SET transcriptionStatus = 'PROCESSING'
				WHERE id = ${video.id}
				AND (transcriptionStatus IS NULL OR transcriptionStatus <> 'COMPLETE')
			`),
			);
		}
		if (existing?.state === "accepted")
			return { claim: existing, completed: false };
		const reservation: SpeakerLabelReservation = {
			state: "reserved",
			videoId: video.id,
			ownerId: video.ownerId,
			bucket: video.bucket ?? null,
			storageIntegrationId: video.storageIntegrationId ?? null,
			language,
			token: randomUUID(),
			adopted: existing ? true : undefined,
		};
		requireOneWrite(
			await tx.execute(
				existing
					? sql`
			UPDATE outbox SET payload = ${JSON.stringify(reservation)}, createdAt = NOW(3)
			WHERE videoId = ${video.id} AND job = ${SPEAKER_LABEL_JOB}
		`
					: sql`
			INSERT INTO outbox (videoId, revisionId, job, payload, createdAt)
			VALUES (${video.id}, 'speaker-label-v1', ${SPEAKER_LABEL_JOB},
				${JSON.stringify(reservation)}, NOW(3))
		`,
			),
		);
		return { claim: reservation, completed: false };
	});
}

export async function reserveSpeakerLabelSubmit(
	source: SpeakerLabelSource,
	language: AiGenerationLanguage,
	reservationToken?: string,
	audioBuffer?: Uint8Array,
): Promise<{ submit: boolean; claim: SpeakerLabelClaim }> {
	return db().transaction(async (tx) => {
		const video = await lockRecording(source.videoId, tx);
		if (video.transcriptionStatus === "COMPLETE") {
			throw new FatalError("Speaker-label transcription already completed");
		}
		const current = await loadSpeakerLabelSource(
			source.videoId,
			source.ownerId,
			tx,
		);
		if (!sameSource(source, current)) {
			throw new FatalError(
				"Speaker-label source changed; reconciliation required",
			);
		}
		const existing = await loadSpeakerLabelClaim(source.videoId, tx);
		if (!existing || existing.language !== language) {
			throw new FatalError("Speaker-label reservation required");
		}
		if (
			(existing.state === "reserved" || reservationToken !== undefined) &&
			existing.token !== reservationToken
		) {
			throw new FatalError(
				"Speaker-label reservation changed; reconciliation required",
			);
		}
		if (existing.state !== "reserved") {
			if (!sameSource(source, existing))
				throw new FatalError("Speaker-label claim source mismatch");
			if (!existing.transcriptId)
				throw new FatalError(
					"Speaker-labeled submission outcome unknown; do not resubmit",
				);
			return { submit: false, claim: existing };
		}
		if (
			existing.ownerId !== source.ownerId ||
			existing.bucket !== source.bucket ||
			existing.storageIntegrationId !== source.storageIntegrationId
		) {
			throw new FatalError(
				"Speaker-label reservation changed; reconciliation required",
			);
		}
		if (
			!existing.audio ||
			!sameSource(source, existing.audio) ||
			(existing.audio.objectKey !== undefined &&
				existing.audio.objectKey !==
					speakerLabelTempAudioKey(source.videoId, existing.token)) ||
			!audioBuffer ||
			existing.audio.bytes !== audioBuffer.byteLength ||
			existing.audio.sha256 !==
				createHash("sha256").update(audioBuffer).digest("hex")
		) {
			throw new FatalError("Speaker-label verified extraction bytes mismatch");
		}
		const claim: SpeakerLabelClaim = {
			...source,
			state: "submitting",
			language,
			token: existing.token,
			adopted: existing.adopted,
			deadlineMs: Date.now() + SPEAKER_LABEL_DEADLINE_MS,
			http: { audio: existing.audio, uploadSpent: true },
		};
		requireOneWrite(
			await tx.execute(sql`
			UPDATE outbox SET payload = ${JSON.stringify(claim)}
			WHERE videoId = ${source.videoId} AND job = ${SPEAKER_LABEL_JOB}
		`),
		);
		return { submit: true, claim };
	});
}

export async function bindSpeakerLabelAudio(
	source: SpeakerLabelSource,
	token: string | undefined,
	buffer: Uint8Array,
	durationSeconds: number,
	writeAudio?: (objectKey: string) => Promise<void>,
) {
	if (!token) {
		throw new FatalError("Speaker-label reservation required");
	}
	const objectKey = speakerLabelTempAudioKey(source.videoId, token);
	const audio = audioSchema.parse({
		...source,
		sha256: createHash("sha256").update(buffer).digest("hex"),
		bytes: buffer.byteLength,
		durationSeconds,
		objectKey,
	});
	await db().transaction(async (tx) => {
		await lockRecording(source.videoId, tx);
		const current = await loadSpeakerLabelSource(
			source.videoId,
			source.ownerId,
			tx,
		);
		const claim = await loadSpeakerLabelClaim(source.videoId, tx);
		if (
			!claim ||
			claim.state !== "reserved" ||
			claim.token !== token ||
			claim.ownerId !== source.ownerId ||
			claim.bucket !== source.bucket ||
			claim.storageIntegrationId !== source.storageIntegrationId ||
			!sameSource(source, current) ||
			(claim.audio &&
				JSON.stringify({
					...claim.audio,
					objectKey: claim.audio.objectKey ?? objectKey,
				}) !== JSON.stringify(audio))
		) {
			throw new FatalError(
				"Speaker-label extraction binding changed; reconciliation required",
			);
		}
		requireOneWrite(
			await tx.execute(sql`
			UPDATE outbox SET payload = ${JSON.stringify({ ...claim, audio })}
			WHERE videoId = ${source.videoId} AND job = ${SPEAKER_LABEL_JOB}
		`),
		);
		await writeAudio?.(objectKey);
	});
	return objectKey;
}

export async function reserveSpeakerLabelHttpSubmit(
	claim: SpeakerLabelClaim,
	uploadHandle: string,
): Promise<SpeakerLabelClaim> {
	if (!opaqueHandle.safeParse(uploadHandle).success) {
		throw new FatalError("Speaker-label upload response invalid");
	}
	return db().transaction(async (tx) => {
		await lockRecording(claim.videoId, tx);
		const source = await loadSpeakerLabelSource(
			claim.videoId,
			claim.ownerId,
			tx,
		);
		const current = await loadSpeakerLabelClaim(claim.videoId, tx);
		if (
			!current ||
			current.state !== "submitting" ||
			JSON.stringify(current) !== JSON.stringify(claimSchema.parse(claim)) ||
			!sameSource(current, source) ||
			!current.http ||
			current.http.submitSpent ||
			current.http.uploadHandle ||
			Date.now() >= current.deadlineMs
		) {
			throw new FatalError(
				"Speaker-label HTTP budget unavailable; do not resubmit",
			);
		}
		const next: SpeakerLabelClaim = {
			...current,
			http: { ...current.http, uploadHandle, submitSpent: true },
		};
		requireOneWrite(
			await tx.execute(sql`
			UPDATE outbox SET payload = ${JSON.stringify(next)}
			WHERE videoId = ${claim.videoId} AND job = ${SPEAKER_LABEL_JOB}
		`),
		);
		return next;
	});
}

export async function persistSpeakerLabelId(
	claim: SpeakerLabelClaim,
	transcriptId: string,
): Promise<void> {
	if (!transcriptIdSchema.safeParse(transcriptId).success)
		throw new FatalError("Speaker-label accepted ID required");
	await db().transaction(async (tx) => {
		await lockRecording(claim.videoId, tx);
		const current = await loadSpeakerLabelClaim(claim.videoId, tx);
		if (
			!current ||
			current.state !== "submitting" ||
			current.token !== claim.token ||
			current.transcriptId ||
			!current.http?.submitSpent ||
			JSON.stringify(current) !== JSON.stringify(claimSchema.parse(claim))
		) {
			throw new FatalError(
				"Speaker-label claim changed; reconciliation required",
			);
		}
		requireOneWrite(
			await tx.execute(sql`
			UPDATE outbox SET payload = ${JSON.stringify({ ...current, state: "accepted", transcriptId })}
			WHERE videoId = ${claim.videoId} AND job = ${SPEAKER_LABEL_JOB}
		`),
		);
	});
	const saved = await loadSpeakerLabelClaim(claim.videoId);
	if (saved?.token !== claim.token || saved.transcriptId !== transcriptId) {
		throw new FatalError("Speaker-label accepted ID requires reconciliation");
	}
}

export async function assertSpeakerLabelSource(claim: SpeakerLabelClaim) {
	const current = await loadSpeakerLabelSource(claim.videoId, claim.ownerId);
	if (!sameSource(claim, current)) {
		throw new FatalError(
			"Speaker-label source changed; reconciliation required",
		);
	}
}

export async function assertNoSpeakerLabelClaim(videoId: string) {
	await db().transaction(async (tx) => {
		await lockRecording(videoId, tx);
		if (await loadSpeakerLabelClaim(videoId, tx)) {
			throw new FatalError(
				"Speaker-label claim holds this recording; no fallback submission",
			);
		}
		// This fence only excludes labels; legacy step retries keep their existing semantics.
		if (await hasLegacyTranscriptAdmission(videoId, tx)) return;
		if (speakerLabelSelection()?.split("/")[1] === videoId) {
			throw new FatalError(
				"Speaker-label claim holds this recording; no fallback submission",
			);
		}
		requireOneWrite(
			await tx.execute(sql`
			INSERT INTO outbox (videoId, revisionId, job, payload, createdAt)
			VALUES (${videoId}, 'legacy-transcript-v1', ${LEGACY_TRANSCRIPT_JOB},
				${JSON.stringify({ videoId })}, NOW(3))
		`),
		);
	});
}

const providerResult = z.object({
	id: z.string().min(1),
	status: z.enum(["queued", "processing", "completed", "error"]),
	error: z.string().nullish(),
	audio_duration: z.number().finite().nonnegative().nullish(),
	words: z.array(z.record(z.unknown())).nullish(),
	language_code: z.unknown(),
	speech_model_used: z.unknown(),
});

export async function pollSpeakerLabelTranscript(claim: SpeakerLabelClaim) {
	if (
		claim.state !== "accepted" ||
		!transcriptIdSchema.safeParse(claim.transcriptId).success
	) {
		throw new FatalError(
			"Speaker-label unknown outcome requires reconciliation",
		);
	}
	while (Date.now() < claim.deadlineMs) {
		const response = await fetch(
			`https://api.assemblyai.com/v2/transcript/${encodeURIComponent(claim.transcriptId)}`,
			{
				method: "GET",
				redirect: "manual",
				headers: { Authorization: serverEnv().ASSEMBLY_API_KEY as string },
				signal: AbortSignal.timeout(
					Math.max(1, Math.min(15_000, claim.deadlineMs - Date.now())),
				),
			},
		);
		let waitMs = 3000;
		if (response.ok) {
			const parsed = providerResult.safeParse(await response.json());
			if (!parsed.success || parsed.data.id !== claim.transcriptId) {
				throw new FatalError(
					"Speaker-labeled transcript ID or response mismatch",
				);
			}
			if (Date.now() >= claim.deadlineMs) break;
			if (
				parsed.data.status === "completed" ||
				parsed.data.status === "error"
			) {
				return parsed.data;
			}
		} else if (isTransientHttpStatus(response.status)) {
			const retryAfter = response.headers.get("Retry-After");
			const seconds = retryAfter === null ? Number.NaN : Number(retryAfter);
			const delay = Number.isFinite(seconds)
				? seconds * 1000
				: Date.parse(retryAfter ?? "") - Date.now();
			waitMs = Number.isFinite(delay) ? Math.max(waitMs, delay) : 30_000;
			await response.body?.cancel();
		} else {
			await response.body?.cancel();
			throw new FatalError(
				"Speaker-label polling rejected; reconcile known ID",
			);
		}
		await new Promise((resolve) =>
			setTimeout(
				resolve,
				Math.max(0, Math.min(waitMs, claim.deadlineMs - Date.now())),
			),
		);
	}
	throw new FatalError(
		"Speaker-label polling deadline exhausted; reconcile known ID",
	);
}
