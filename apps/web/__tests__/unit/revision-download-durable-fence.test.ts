import { getTableName, type Table } from "drizzle-orm";
import { MySqlDialect } from "drizzle-orm/mysql-core";
import { beforeEach, describe, expect, it, vi } from "vitest";

const transfer = vi.hoisted(() => ({
	calls: 0,
	failed: false,
	hlsFailed: false,
	hlsCalls: 0,
	localReady: false,
	wait: null as Promise<void> | null,
	hlsWait: null as Promise<void> | null,
	waitForSignal: undefined as
		| ((phase: "MP4" | "HLS", input: TransferInput) => Promise<void>)
		| undefined,
}));
vi.mock("server-only", () => ({}));
vi.mock("@cap/database", () => ({ db: () => ({}) }));
vi.mock("@cap/env", () => ({ serverEnv: () => ({}), buildEnv: {} }));
vi.mock("@/lib/revision-media-grant", () => ({
	readArtifactReady: async () => transfer.localReady,
}));
vi.mock("@/lib/instant-finish-source-relocate", () => ({
	runtimeS3Client: vi.fn(),
}));
vi.mock("@/lib/revision-download-artifact", async (original) => ({
	...(await original<typeof import("@/lib/revision-download-artifact")>()),
	persistRevisionDownload: async (input: TransferInput) => {
		transfer.calls += 1;
		await transfer.wait;
		await transfer.waitForSignal?.("MP4", input);
		if (transfer.failed) throw new Error("ReadbackFailed");
		if (input.includeHls && transfer.hlsFailed)
			throw new Error("ThumbnailUnavailable");
		const result =
			input.identity.revisionId === identity.revisionId ? receipt : nextReceipt;
		return input.includeHls ? result : { ...result, hls: undefined };
	},
	persistRevisionHls: async (input: TransferInput) => {
		transfer.hlsCalls += 1;
		await transfer.hlsWait;
		await transfer.waitForSignal?.("HLS", input);
		if (transfer.hlsFailed) throw new Error("ThumbnailUnavailable");
		return (
			input.identity.revisionId === identity.revisionId ? receipt : nextReceipt
		).hls;
	},
}));

import type { DownloadReceipt } from "@/lib/revision-download-artifact";
import {
	pendingRevisionDownloads,
	SUPERSEDED_CHECK_MS,
	SUPERSEDED_MAX_READS,
	sweepRevisionDownloads as startSweep,
	drainRevisionDownloads as sweepRevisionDownloads,
} from "@/lib/revision-download-job";

type TransferInput = Parameters<
	typeof import("@/lib/revision-download-artifact").persistRevisionDownload
>[0];

function pauseTransfer(phase: "MP4" | "HLS") {
	const { promise, resolve } = Promise.withResolvers<void>();
	const paused: { signal?: AbortSignal; release: () => void } = {
		release: resolve,
	};
	transfer.waitForSignal = async (
		activePhase,
		{ identity: revision, signal },
	) => {
		if (activePhase !== phase || revision.revisionId !== identity.revisionId)
			return;
		paused.signal = signal;
		const onAbort = () => resolve();
		signal.addEventListener("abort", onAbort, { once: true });
		await promise;
		signal.removeEventListener("abort", onAbort);
		if (signal.aborted)
			throw new DOMException("Transfer canceled", "AbortError");
	};
	return paused;
}

const dialect = new MySqlDialect();
const identity = {
	ownerId: "owner1234",
	videoId: "video1234",
	revisionId: "revision1234",
	generation: 7,
	sourceId: "source1234",
};
const nextIdentity = { ...identity, revisionId: "revision5678", generation: 8 };
const receipt = makeReceipt(identity);
const nextReceipt = makeReceipt(nextIdentity);

function makeReceipt(revision: typeof identity): DownloadReceipt {
	const artifact = {
		...revision,
		validation: "verified" as const,
		namespace: Array(4).fill("a".repeat(64)).join("/"),
		bucket: "private",
		key: `${revision.ownerId}/${revision.videoId}/private/edited/${revision.revisionId}/${revision.generation}/attempt.mp4`,
		versionId: "version1",
		sha256: "a".repeat(64),
		size: 123,
	};
	return {
		...artifact,
		hls: {
			validation: "verified",
			snapshot: { captionsVtt: "", chapters: [], thumbnailSha256: "" },
			artifacts: Object.fromEntries(
				[
					"playlist.m3u8",
					"init.mp4",
					"seg/0.m4s",
					"captions.vtt",
					"chapters.json",
					"thumbnail.jpg",
				].map((name) => [name, artifact]),
			),
		},
	};
}

function workerDb() {
	const state = {
		currentRevisionId: identity.revisionId,
		currentGeneration: 7,
		tokenChanged: false,
		expired: false,
		expireOnLock: false,
		snapshotChanged: false,
		ready: false,
		receipt: undefined as unknown,
		next: { ready: false, receipt: undefined as unknown },
		localReady: transfer.localReady,
		deleted: false,
		polls: 0,
		attempts: 0,
	};
	const payload = (revisionId: string): Record<string, unknown> => ({
		job: "download",
		videoId: identity.videoId,
		revisionId,
	});
	const jobs = new Map([[1, payload(identity.revisionId)]]);
	const readPublication = vi.fn(() => [
		{
			currentRevisionId: state.currentRevisionId,
			currentGeneration: state.currentGeneration,
		},
	]);
	const app = {
		select() {
			let table = "";
			let params: unknown[] = [];
			const run = () => {
				if (table === "revision_artifact_status") return [];
				if (table === "video_publication") return readPublication();
				if (table === "edit_revision") {
					const next = params.includes(nextIdentity.revisionId);
					return [
						{
							...(next ? nextIdentity : identity),
							metadataSnapshot: {
								downloadArtifact: next ? state.next.receipt : state.receipt,
							},
						},
					];
				}
				if (table === "outbox" && typeof params[0] === "number") {
					const payload = jobs.get(params[0]);
					return payload ? [{ id: params[0], payload: { ...payload } }] : [];
				}
				return [];
			};
			const chain = Object.assign(Promise.resolve().then(run), {
				from(value: Table) {
					table = getTableName(value);
					return chain;
				},
				where(condition: Parameters<MySqlDialect["sqlToQuery"]>[0]) {
					params = dialect.sqlToQuery(condition).params;
					return chain;
				},
				innerJoin() {
					return chain;
				},
				orderBy() {
					return chain;
				},
				limit() {
					return chain;
				},
				for() {
					const due = [...jobs].find(([, payload]) => {
						const now = Number(params[1]);
						return (
							Number(payload.leaseUntilMs ?? 0) <= now &&
							Number(payload.notBeforeMs ?? 0) <= now
						);
					});
					return Promise.resolve(
						due ? [{ id: due[0], payload: { ...due[1] } }] : [],
					);
				},
			});
			return chain;
		},
		update(table: Table) {
			return {
				set(value: Record<string, unknown>) {
					return {
						where: async (
							condition: Parameters<MySqlDialect["sqlToQuery"]>[0],
						) => {
							const [id] = dialect.sqlToQuery(condition).params;
							if (
								getTableName(table) === "outbox" &&
								typeof id === "number" &&
								value.payload
							)
								jobs.set(id, value.payload as Record<string, unknown>);
							if (value.state === "READY") state.ready = true;
						},
					};
				},
			};
		},
		delete() {
			return {
				where: async (condition: Parameters<MySqlDialect["sqlToQuery"]>[0]) => {
					const [id, token] = dialect.sqlToQuery(condition).params;
					if (typeof id !== "number" || jobs.get(id)?.leaseToken !== token)
						return;
					jobs.delete(id);
					if (id === 1) state.deleted = true;
				},
			};
		},
		transaction: async <T>(run: (tx: unknown) => Promise<T>): Promise<T> =>
			run(app),
		execute: async (query: Parameters<MySqlDialect["sqlToQuery"]>[0]) => {
			const compiled = dialect.sqlToQuery(query);
			if (compiled.sql.includes("FOR UPDATE")) {
				await Promise.resolve();
				if (state.expireOnLock) state.expired = true;
				return [[{ revisionId: identity.revisionId }], []];
			}
			expect(compiled.sql).toContain("p.currentGeneration = r.generation");
			expect(compiled.sql).toContain(
				"p.currentRevisionId = BINARY r.revisionId",
			);
			expect(compiled.sql).toContain("'$.leaseToken'");
			expect(compiled.sql).toContain("'$.leaseUntilMs'");
			expect(compiled.sql).toContain("UNIX_TIMESTAMP(CURRENT_TIMESTAMP(3))");
			expect(compiled.params).toContain(
				jobs.get(Number(compiled.params[0]))?.leaseToken,
			);
			const stored = compiled.params.find(
				(value) => typeof value === "string" && value.startsWith('{"ownerId"'),
			);
			if (typeof stored !== "string") throw new Error("Missing receipt");
			const completed = JSON.parse(stored) as DownloadReceipt;
			if (completed.hls) {
				expect(compiled.sql).toContain("'$.captionsVtt'");
				expect(compiled.sql).toContain("'$.chapters'");
				expect(compiled.sql).toContain("'$.thumbnailSha256'");
			}
			const allowed =
				(!completed.hls || !state.snapshotChanged) &&
				!state.tokenChanged &&
				!state.expired &&
				state.currentRevisionId === completed.revisionId &&
				state.currentGeneration === completed.generation;
			if (allowed) {
				if (completed.revisionId === identity.revisionId) {
					state.ready = true;
					state.receipt = completed;
				} else {
					state.next.ready = true;
					state.next.receipt = completed;
				}
			}
			return [{ affectedRows: allowed ? 2 : 0 }, []];
		},
	};
	const saveNextRevision = () => {
		state.currentRevisionId = nextIdentity.revisionId;
		state.currentGeneration = nextIdentity.generation;
		jobs.set(2, payload(nextIdentity.revisionId));
	};
	return { app, state, jobs, readPublication, saveNextRevision };
}

describe("post-await durable job completion fencing", () => {
	beforeEach(() => {
		Object.assign(transfer, {
			calls: 0,
			failed: false,
			hlsFailed: false,
			hlsCalls: 0,
			localReady: false,
			wait: null,
			hlsWait: null,
			waitForSignal: undefined,
		});
		vi.spyOn(console, "error").mockImplementation(() => {});
	});
	it.each(["HLS", "MP4"] as const)(
		"aborts superseded %s and completes the next save in the same drain",
		async (phase) => {
			vi.useFakeTimers();
			const { app, state, jobs, saveNextRevision } = workerDb();
			const update = vi.spyOn(app, "update");
			const paused = pauseTransfer(phase);
			const requestDownload = vi.fn(async () => ({ status: 200 }));
			const run = sweepRevisionDownloads(app, {
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload,
				},
			});
			try {
				await vi.advanceTimersByTimeAsync(90_000);
				expect(paused.signal?.aborted).toBe(false);
				expect(state.ready).toBe(phase === "HLS");
				const oldReceipt = state.receipt;
				const leaseUntil = jobs.get(1)?.leaseUntilMs;
				expect(leaseUntil).toBeGreaterThan(Date.now() + SUPERSEDED_CHECK_MS);

				saveNextRevision();
				expect(state.next.ready).toBe(false);
				await vi.advanceTimersByTimeAsync(SUPERSEDED_CHECK_MS + 1);
				expect(paused.signal?.reason).toMatchObject({
					name: "RevisionSuperseded",
				});
				await run;

				expect(state.deleted).toBe(true);
				expect(state.ready).toBe(phase === "HLS");
				expect(state.receipt).toBe(oldReceipt);
				expect(state.next).toEqual({ ready: true, receipt: nextReceipt });
				expect(jobs.size).toBe(0);
				expect(update).toHaveBeenCalledTimes(2);
				expect(requestDownload.mock.calls).toHaveLength(2);
				expect(requestDownload).toHaveBeenLastCalledWith(
					expect.objectContaining({ revisionId: nextIdentity.revisionId }),
				);
				expect(console.error).not.toHaveBeenCalled();
				expect(vi.getTimerCount()).toBe(0);
			} finally {
				paused.release();
				await run;
				vi.useRealTimers();
			}
		},
	);
	it.each(["HLS", "MP4"] as const)(
		"drops superseded %s when the save lands between watcher polls",
		async (phase) => {
			vi.useFakeTimers();
			const { app, state, jobs, saveNextRevision } = workerDb();
			const paused = pauseTransfer(phase);
			const requestDownload = vi.fn(async () => ({ status: 200 }));
			const run = sweepRevisionDownloads(app, {
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload,
				},
			});
			try {
				await vi.advanceTimersByTimeAsync(90_000);
				saveNextRevision();
				// Transfer finishes before the next watcher poll.
				paused.release();
				await vi.advanceTimersByTimeAsync(1);
				await run;

				expect(paused.signal?.aborted).toBe(false);
				expect(state.deleted).toBe(true);
				expect(state.next).toEqual({ ready: true, receipt: nextReceipt });
				expect(jobs.size).toBe(0);
				expect(console.error).not.toHaveBeenCalled();
				expect(vi.getTimerCount()).toBe(0);
			} finally {
				paused.release();
				await run;
				vi.useRealTimers();
			}
		},
	);
	// The database layer awaits the read, so a stalled read is a promise that never settles.
	type ReadImpl = Parameters<
		ReturnType<typeof workerDb>["readPublication"]["mockImplementation"]
	>[0];
	const stalledRead = (() => new Promise(() => {})) as unknown as ReadImpl;
	const origin = () => ({
		prepareRevision: vi.fn(),
		selectFrames: vi.fn(),
		fetchArtifact: vi.fn(),
		requestDownload: async () => ({ status: 200 }),
	});
	it("still drops a superseded transfer after a publication read stalls", async () => {
		vi.useFakeTimers();
		const { app, state, readPublication, saveNextRevision } = workerDb();
		const paused = pauseTransfer("MP4");
		const run = sweepRevisionDownloads(app, { origin: origin() });
		try {
			await vi.advanceTimersByTimeAsync(0);
			readPublication.mockImplementationOnce(stalledRead);
			await vi.advanceTimersByTimeAsync(SUPERSEDED_CHECK_MS);
			expect(paused.signal?.aborted).toBe(false);
			saveNextRevision();
			await vi.advanceTimersByTimeAsync(2 * SUPERSEDED_CHECK_MS + 1);
			expect(paused.signal?.reason).toMatchObject({
				name: "RevisionSuperseded",
			});
			await run;
			expect(state.next).toEqual({ ready: true, receipt: nextReceipt });
			expect(vi.getTimerCount()).toBe(0);
		} finally {
			paused.release();
			await run;
			vi.useRealTimers();
		}
	});
	it("caps outstanding publication reads while the database stalls", async () => {
		vi.useFakeTimers();
		const { app, state, readPublication } = workerDb();
		const paused = pauseTransfer("MP4");
		const run = sweepRevisionDownloads(app, { origin: origin() });
		try {
			await vi.advanceTimersByTimeAsync(0);
			const before = readPublication.mock.calls.length;
			const real = readPublication.getMockImplementation() as ReadImpl;
			readPublication.mockImplementation(stalledRead);
			await vi.advanceTimersByTimeAsync(10 * SUPERSEDED_CHECK_MS);
			expect(readPublication.mock.calls.length - before).toBe(
				SUPERSEDED_MAX_READS,
			);
			expect(paused.signal?.aborted).toBe(false);

			readPublication.mockImplementation(real);
			paused.release();
			await run;
			expect(state.receipt).toEqual(receipt);
			expect(vi.getTimerCount()).toBe(0);
		} finally {
			paused.release();
			await run;
			vi.useRealTimers();
		}
	});
	it("keeps the current transfer running after a transient publication read error", async () => {
		vi.useFakeTimers();
		const { app, state, readPublication } = workerDb();
		const paused = pauseTransfer("MP4");
		const run = sweepRevisionDownloads(app, {
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		});
		try {
			await vi.advanceTimersByTimeAsync(0);
			expect(paused.signal?.aborted).toBe(false);
			readPublication.mockImplementationOnce(() => {
				throw new Error("Transient publication read error");
			});
			await vi.advanceTimersByTimeAsync(SUPERSEDED_CHECK_MS);
			expect(readPublication).toHaveBeenCalledTimes(2);
			expect(paused.signal?.aborted).toBe(false);
			await vi.advanceTimersByTimeAsync(SUPERSEDED_CHECK_MS);
			expect(readPublication).toHaveBeenCalledTimes(3);
			expect(paused.signal?.aborted).toBe(false);

			paused.release();
			await run;
			expect(state.receipt).toEqual(receipt);
			expect(state.deleted).toBe(true);
			expect(console.error).not.toHaveBeenCalled();
			expect(vi.getTimerCount()).toBe(0);
		} finally {
			paused.release();
			await run;
			vi.useRealTimers();
		}
	});
	it("does not hold the publication tick while a single background export is in flight", async () => {
		let release = () => {};
		transfer.wait = new Promise<void>((resolve) => {
			release = resolve;
		});
		const { app, state } = workerDb();
		const input = {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		};
		try {
			await startSweep(app, input);
			await vi.waitFor(() => expect(transfer.calls).toBe(1));
			expect(state.ready).toBe(false);
			await startSweep(app, input);
			expect(transfer.calls).toBe(1);
		} finally {
			release();
			await pendingRevisionDownloads();
		}
		expect(state.ready).toBe(true);
	});
	it.each([
		"revision",
		"generation",
		"lease-replaced",
		"lease-expired",
		"side-snapshot",
	])("cannot publish after %s changes during upload/readback", async (race) => {
		let release = () => {};
		transfer.wait = new Promise<void>((resolve) => {
			release = resolve;
		});
		const { app, state } = workerDb();
		const run = sweepRevisionDownloads(app, {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		});
		try {
			await vi.waitFor(() => expect(transfer.calls).toBe(1));
			if (race === "revision") state.currentRevisionId = "newrevision";
			if (race === "generation") state.currentGeneration += 1;
			if (race === "lease-replaced") state.tokenChanged = true;
			if (race === "lease-expired") state.expired = true;
			if (race === "side-snapshot") state.snapshotChanged = true;
		} finally {
			release();
			await run;
		}
		expect(state.ready).toBe(race === "side-snapshot");
		if (race === "side-snapshot") {
			expect((state.receipt as DownloadReceipt).hls).toBeUndefined();
		} else expect(state.receipt).toBeUndefined();
		// A superseded job releases its slot (vk-148).
		expect(state.deleted).toBe(race === "revision");
	});
	it.each([
		"revision",
		"generation",
		"lease-replaced",
		"lease-expired",
		"lock-wait-expired",
	])(
		"cannot mark READY after %s changed during the origin await",
		async (race) => {
			const { app, state } = workerDb();
			await sweepRevisionDownloads(app, {
				limit: 1,
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload: async () => {
						await Promise.resolve();
						if (race === "revision") state.currentRevisionId = "newrevision";
						if (race === "generation") state.currentGeneration += 1;
						if (race === "lease-replaced") state.tokenChanged = true;
						if (race === "lease-expired") state.expired = true;
						if (race === "lock-wait-expired") state.expireOnLock = true;
						return { status: 200 };
					},
				},
			});
			expect(state.ready).toBe(false);
			expect(transfer.calls).toBe(1);
			expect(state.receipt).toBeUndefined();
			expect(state.deleted).toBe(race === "revision");
		},
	);
	it("records the verified receipt and consumes the held job when still current", async () => {
		const { app, state } = workerDb();
		await sweepRevisionDownloads(app, {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		});
		expect(state.ready).toBe(true);
		expect(state.receipt).toEqual(receipt);
		expect(state.deleted).toBe(true);
	});
	it("old local-only READY still performs the durability transfer", async () => {
		transfer.localReady = true;
		const { app, state } = workerDb();
		await sweepRevisionDownloads(app, {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		});
		expect(transfer.calls).toBe(1);
		expect(state.receipt).toEqual(receipt);
		expect(state.localReady).toBe(true);
	});
	it.each([
		"revision",
		"generation",
		"lease-replaced",
		"lease-expired",
		"side-snapshot",
	])(
		"retains MP4 but cannot attach HLS after %s changes during side readback",
		async (race) => {
			let release = () => {};
			transfer.hlsWait = new Promise<void>((resolve) => {
				release = resolve;
			});
			const { app, state } = workerDb();
			const run = sweepRevisionDownloads(app, {
				limit: 1,
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload: async () => ({ status: 200 }),
				},
			});
			try {
				await vi.waitFor(() => expect(transfer.hlsCalls).toBe(1));
				expect(state.ready).toBe(true);
				expect((state.receipt as DownloadReceipt).hls).toBeUndefined();
				if (race === "revision") state.currentRevisionId = "newrevision";
				if (race === "generation") state.currentGeneration += 1;
				if (race === "lease-replaced") state.tokenChanged = true;
				if (race === "lease-expired") state.expired = true;
				if (race === "side-snapshot") state.snapshotChanged = true;
			} finally {
				release();
				await run;
			}
			expect((state.receipt as DownloadReceipt).hls).toBeUndefined();
			expect(state.deleted).toBe(race === "revision");
			expect(transfer.calls).toBe(1);
		},
	);
	it("publishes verified MP4 independently of permanent thumbnail failure", async () => {
		transfer.hlsFailed = true;
		const { app, state } = workerDb();
		await sweepRevisionDownloads(app, {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload: async () => ({ status: 200 }),
			},
		});
		expect(state.ready).toBe(true);
		expect(state.receipt).toEqual({ ...receipt, hls: undefined });
		expect(state.deleted).toBe(false);
		expect(transfer.calls).toBe(1);
	});
	it("reuses a verified READY MP4 when HLS backfill fails", async () => {
		transfer.localReady = true;
		transfer.hlsFailed = true;
		const { app, state } = workerDb();
		state.receipt = { ...receipt, hls: undefined };
		const requestDownload = vi.fn(async () => ({ status: 202 }));
		await sweepRevisionDownloads(app, {
			limit: 1,
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload,
			},
		});
		expect(transfer.hlsCalls).toBe(1);
		expect(transfer.calls).toBe(0);
		expect(requestDownload).not.toHaveBeenCalled();
		expect(state.receipt).toEqual({ ...receipt, hls: undefined });
	});
	it("readback failure is contained by the background sweep and cannot change publication", async () => {
		transfer.failed = true;
		const { app, state } = workerDb();
		await expect(
			sweepRevisionDownloads(app, {
				limit: 1,
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload: async () => ({ status: 200 }),
				},
			}),
		).resolves.toBeUndefined();
		expect(state.ready).toBe(false);
		expect(state.currentRevisionId).toBe(identity.revisionId);
		expect(state.receipt).toBeUndefined();
	});
});
