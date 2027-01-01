import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { FatalError } from "workflow";
import { loadSpeakerLabelSource } from "@/lib/speaker-label-claim";
import {
	submitSpeakerLabeledTranscription,
	transcribeVideoWorkflow,
} from "@/workflows/transcribe";
import { assemblyAIEditResponse } from "../fixtures/assemblyai-edit-response";

const mocks = vi.hoisted(() => ({
	sleep: vi.fn(),
	submit: vi.fn(),
	upload: vi.fn(),
	probe: vi.fn(),
}));

const requestedAt = Date.parse("2026-12-31T12:00:00Z");
const sourceKey = "private/source/video-123/original";
const sourceSha256 = "a".repeat(64);
const reservation = {
	state: "reserved",
	videoId: "video-123",
	ownerId: "user-456",
	bucket: null,
	storageIntegrationId: null,
	language: "auto",
	token: "00000000-0000-4000-8000-000000000001",
};
const payload = {
	videoId: reservation.videoId,
	userId: reservation.ownerId,
	aiGenerationEnabled: false,
};
const video = {
	id: reservation.videoId,
	ownerId: reservation.ownerId,
	bucket: null as string | null,
	storageIntegrationId: null,
	transcriptionStatus: "PROCESSING",
	createdAt: new Date(requestedAt),
	source: { type: "webMP4" },
	duration: 4,
};
let claim: Record<string, unknown> | null;
let now: number;
let readyAt: number;
let sourceReads: number;

vi.mock("@cap/env", () => ({
	serverEnv: () => ({
		ASSEMBLY_API_KEY: "synthetic",
		CAP_TRANSCRIPT_SPEAKER_LABELS_SINCE: String(requestedAt),
	}),
}));
vi.mock("workflow", async (importOriginal) => ({
	...(await importOriginal<typeof import("workflow")>()),
	sleep: mocks.sleep,
}));
vi.mock("workflow/api", () => ({ start: vi.fn() }));
vi.mock("drizzle-orm", () => ({
	and: vi.fn(),
	eq: vi.fn(),
	isNull: vi.fn(),
	sql: (strings: TemplateStringsArray, ...values: unknown[]) => ({
		text: strings.join("?"),
		values,
	}),
}));
vi.mock("@cap/database/schema", () => ({
	organizations: {},
	sourceRelocation: {},
	videoEdits: {},
	videos: {},
	videoUploads: {},
}));

const queries = {
	execute: async ({ text, values }: { text: string; values: unknown[] }) => {
		if (text.includes("FROM videos v")) {
			sourceReads++;
			if (values[1] !== video.ownerId) return [[]];
			return [
				[
					{
						...video,
						videoId: video.id,
						sourceType: video.source.type,
						sourceKey: now >= readyAt ? sourceKey : null,
						sourceSha256,
					},
				],
			];
		}
		if (text.includes("FROM videos WHERE")) return [[video]];
		if (text.includes("FROM outbox"))
			return [
				claim && values.includes("speaker-label-submit")
					? [{ payload: claim }]
					: [],
			];
		if (text.includes("FROM source_object")) return [[]];
		if (text.includes("INSERT INTO outbox"))
			claim = JSON.parse(String(values[2]));
		if (text.includes("UPDATE outbox")) claim = JSON.parse(String(values[0]));
		if (text.includes("UPDATE videos"))
			video.transcriptionStatus = "PROCESSING";
		return [{ affectedRows: 1 }];
	},
	select: () => ({
		from: () => ({
			leftJoin: () => ({ where: async () => [{ video: { ...video } }] }),
			where: () =>
				Object.assign(Promise.resolve([]), { limit: async () => [] }),
		}),
	}),
	update: () => ({
		set: (values: Partial<typeof video>) => ({
			where: async () => {
				Object.assign(video, values);
				return [{ affectedRows: 1 }];
			},
		}),
	}),
};
const database = {
	...queries,
	transaction: async (run: (tx: typeof queries) => Promise<unknown>) =>
		run(queries),
};
vi.mock("@cap/database", () => ({ db: () => database }));

function pipeValue(value: unknown) {
	return { pipe: (runner: (input: unknown) => unknown) => runner(value) };
}
vi.mock("@cap/web-backend/src/Storage/index", () => ({
	Storage: {
		getAccessForVideo: () =>
			pipeValue([
				{
					getInternalSignedObjectUrl: () =>
						pipeValue("https://storage.test/object"),
					putObject: () => pipeValue(undefined),
					deleteObject: () => pipeValue(undefined),
				},
			]),
	},
}));
vi.mock("@/lib/workflow-runtime", () => ({
	runWorkflowPromise: (value: unknown) => Promise.resolve(value),
}));
vi.mock("@/lib/video-storage", () => ({
	decodeStorageVideo: (value: unknown) => value,
}));
vi.mock("@/lib/media-client", () => ({
	isMediaServerConfigured: () => true,
	probeVideoViaMediaServer: mocks.probe,
	extractAudioViaMediaServer: async () => Buffer.alloc(8),
}));
vi.mock("@/lib/audio-extract", () => ({ verifyExtractedMp3: async () => 4 }));
vi.mock("@/lib/edit-transcript-storage", () => ({
	encryptEditTranscriptObject: (value: string) => value,
}));
vi.mock("@/lib/generate-ai", () => ({ startAiGeneration: vi.fn() }));
vi.mock("@/lib/source-prepare-worker", () => ({
	enqueueSourceCaptionsAfterTranscript: vi.fn(),
}));

beforeEach(() => {
	now = requestedAt;
	readyAt = requestedAt;
	sourceReads = 0;
	claim = null;
	video.transcriptionStatus = "PROCESSING";
	video.ownerId = reservation.ownerId;
	video.bucket = null;
	video.source.type = "webMP4";
	vi.spyOn(Date, "now").mockImplementation(() => now);
	mocks.sleep.mockReset().mockImplementation(async (duration: number) => {
		now += duration;
	});
	mocks.probe.mockReset().mockResolvedValue({ audioCodec: "aac" });
	vi.stubGlobal("fetch", async (url: string) => {
		switch (url) {
			case "https://api.assemblyai.com/v2/upload":
				mocks.upload();
				return Response.json({ upload_url: "opaque-handle" });
			case "https://api.assemblyai.com/v2/transcript":
				mocks.submit();
				return Response.json({ id: "labeled-job" });
			case "https://api.assemblyai.com/v2/transcript/labeled-job":
				return Response.json({
					...assemblyAIEditResponse,
					id: "labeled-job",
				});
			case "https://storage.test/object":
				return new Response(new ArrayBuffer(8));
			default:
				throw new Error(`Unexpected URL: ${url}`);
		}
	});
});

afterEach(() => vi.unstubAllGlobals());

it("submits once when preservation outlasts the old queue retry budget", async () => {
	readyAt += 13 * 60_000;
	await expect(transcribeVideoWorkflow(payload)).resolves.toMatchObject({
		success: true,
	});
	expect(now).toBeGreaterThan(requestedAt + 48 * 5_000);
	expect(sourceReads).toBeLessThan(20);
	expect(mocks.sleep.mock.calls.slice(0, 4)).toEqual([
		[15_000],
		[30_000],
		[60_000],
		[120_000],
	]);
	expect(mocks.upload).toHaveBeenCalledOnce();
	expect(mocks.submit).toHaveBeenCalledOnce();
	expect(video.transcriptionStatus).toBe("COMPLETE");
});

it("times out without submitting and leaves the reservation recoverable", async () => {
	readyAt = Infinity;
	await expect(transcribeVideoWorkflow(payload)).rejects.toMatchObject({
		name: "FatalError",
		message:
			"Timed out after 6 hours waiting for the speaker-label preserved source",
	});
	expect(now - requestedAt).toBe(6 * 60 * 60_000);
	expect(mocks.probe).not.toHaveBeenCalled();
	expect(mocks.upload).not.toHaveBeenCalled();
	expect(mocks.submit).not.toHaveBeenCalled();
	expect(video.transcriptionStatus).toBe("ERROR");
	expect(claim).toMatchObject({ state: "reserved" });
	readyAt = now;
	await expect(transcribeVideoWorkflow(payload)).resolves.toMatchObject({
		success: true,
	});
	expect(mocks.submit).toHaveBeenCalledOnce();
});

it.each([
	{
		message: "source requires reconciliation",
		change: () => {
			video.ownerId = "other-owner";
		},
	},
	{
		message: "recording storage changed",
		change: () => {
			video.bucket = "other-bucket";
		},
	},
	{
		message: "transcription already completed",
		change: () => {
			video.transcriptionStatus = "COMPLETE";
		},
	},
	{
		message: "completed original source unavailable",
		change: () => {
			video.source.type = "desktopMP4";
		},
	},
])("stops a pending wait on $message", async ({ change, message }) => {
	readyAt = Infinity;
	mocks.sleep.mockImplementationOnce(async (duration: number) => {
		now += duration;
		change();
	});
	await expect(transcribeVideoWorkflow(payload)).rejects.toMatchObject({
		name: "FatalError",
		message: expect.stringContaining(message),
	});
	expect(mocks.sleep).toHaveBeenCalledOnce();
	expect(mocks.probe).not.toHaveBeenCalled();
	expect(mocks.upload).not.toHaveBeenCalled();
	expect(mocks.submit).not.toHaveBeenCalled();
});

it("rotates a dead run's reservation and fences the old token before submission", async () => {
	claim = { ...reservation };
	const source = await loadSpeakerLabelSource(payload.videoId, payload.userId);
	mocks.probe.mockImplementationOnce(async () => {
		expect(claim).toMatchObject({ state: "reserved" });
		expect(claim?.token).not.toBe(reservation.token);
		await expect(
			submitSpeakerLabeledTranscription(
				"https://storage.test/object",
				"auto",
				source,
				reservation.token,
			),
		).rejects.toThrow("reservation changed");
		expect(mocks.upload).not.toHaveBeenCalled();
		expect(mocks.submit).not.toHaveBeenCalled();
		return { audioCodec: "aac" };
	});
	await expect(transcribeVideoWorkflow(payload)).resolves.toMatchObject({
		success: true,
	});
	expect(claim).toMatchObject({
		state: "accepted",
		transcriptId: "labeled-job",
	});
	expect(mocks.upload).toHaveBeenCalledOnce();
	expect(mocks.submit).toHaveBeenCalledOnce();
});

it("keeps a post-reserved claim without a transcript ID fail-closed", async () => {
	const submitting = {
		...reservation,
		state: "submitting",
		sourceKey,
		sourceSha256,
		deadlineMs: now + 60_000,
	};
	claim = submitting;
	await expect(transcribeVideoWorkflow(payload)).rejects.toThrow(FatalError);
	await expect(transcribeVideoWorkflow(payload)).rejects.toThrow(
		"outcome unknown",
	);
	expect(claim).toEqual(submitting);
	expect(mocks.sleep).not.toHaveBeenCalled();
	expect(mocks.upload).not.toHaveBeenCalled();
	expect(mocks.submit).not.toHaveBeenCalled();
});
