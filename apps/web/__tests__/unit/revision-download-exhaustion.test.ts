import { getTableName, type Table } from "drizzle-orm";
import { MySqlDialect } from "drizzle-orm/mysql-core";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("@cap/env", () => ({
	buildEnv: { NEXT_PUBLIC_WEB_URL: "http://127.0.0.1:3000" },
	serverEnv: () => ({ NEXTAUTH_SECRET: "test-secret-with-enough-entropy" }),
}));
vi.mock("@/lib/server", () => ({
	runPromise: async (effect: unknown) => effect,
}));
vi.mock("@cap/database", () => ({
	db: () => ({ execute: async () => [] }),
}));
vi.mock("@cap/web-backend", () => ({
	VideosPolicy: class VideosPolicy {},
	provideOptionalAuth: <T>(effect: T) => effect,
}));

import {
	revisionArtifactStatus,
	revisionOutbox,
	videoPublication,
} from "@cap/database/schema";
import type { DownloadReceipt } from "@/lib/revision-download-artifact";
import {
	DOWNLOAD_MAX_FAILURES,
	DOWNLOAD_MAX_POLLS,
	drainRevisionDownloads as sweepRevisionDownloads,
} from "@/lib/revision-download-job";

const dialect = new MySqlDialect();
const COOLDOWN_MS = 30 * 60 * 1000;
const MAX_FAILED_CYCLES = 3;

type Artifact = {
	revisionId: string;
	videoId: string;
	state: "PENDING" | "FAILED" | "READY";
	attempts: number;
	heartbeatAt: Date | null;
	current: boolean;
	durabilityStarted?: boolean;
	receipt?: DownloadReceipt;
	durationSeconds?: number;
};

type Job = {
	id: number;
	revisionId: string;
	videoId: string;
	payload: Record<string, unknown>;
	createdAt: Date;
};

function queryText(value: unknown): { sql: string; params: unknown[] } {
	try {
		const query = dialect.sqlToQuery(value as never);
		return { sql: query.sql.toLowerCase(), params: [...query.params] };
	} catch {
		return { sql: "", params: [] };
	}
}

function asTime(value: unknown): number | null {
	if (value instanceof Date) return value.getTime();
	if (typeof value !== "string") return null;
	const mysql =
		/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?/.exec(
			value,
		);
	if (mysql) {
		const fraction = mysql[7] ?? "0";
		return Date.UTC(
			Number(mysql[1]),
			Number(mysql[2]) - 1,
			Number(mysql[3]),
			Number(mysql[4]),
			Number(mysql[5]),
			Number(mysql[6]),
			Number(fraction.padEnd(3, "0")),
		);
	}
	const parsed = Date.parse(value);
	return Number.isNaN(parsed) ? null : parsed;
}

function workerDb(artifacts: Artifact[], jobs: Job[], inserted: string[]) {
	let nextId = jobs.reduce((max, job) => Math.max(max, job.id), 0) + 1;
	const database = {
		select() {
			return chain((state) => executeSelect(state));
		},
		insert(table: Table) {
			return {
				values: async (row: {
					revisionId: string;
					videoId: string;
					payload: Record<string, unknown>;
					createdAt: Date;
				}) => {
					if (getTableName(table) !== getTableName(revisionOutbox)) return;
					jobs.push({
						id: nextId,
						revisionId: row.revisionId,
						videoId: row.videoId,
						payload: { ...row.payload },
						createdAt: row.createdAt,
					});
					nextId += 1;
					inserted.push(row.revisionId);
				},
			};
		},
		update(table: Table) {
			return chain((state) => {
				applyUpdate(table, state);
			});
		},
		delete(table: Table) {
			return chain((state) => {
				applyDelete(table, state);
			});
		},
		execute: async (query: unknown) => {
			const { sql, params } = queryText(query);
			const revisionId = params.find(
				(value) => typeof value === "string" && value !== "download",
			);
			const row = artifacts.find((item) => item.revisionId === revisionId);
			if (
				sql.includes("update edit_revision") &&
				row &&
				!row.durabilityStarted
			) {
				row.durabilityStarted = true;
				row.attempts = 0;
			}
			return [{ state: row?.state ?? "PENDING" }];
		},
		transaction: async <T>(fn: (tx: unknown) => Promise<T>) => fn(database),
	};

	function chain(run: (state: QueryState) => unknown) {
		const state: QueryState = {};
		let pending: Promise<unknown> | null = null;
		const start = () => {
			pending ??= Promise.resolve().then(() => run(state));
			return pending;
		};
		const methods = {
			from(table: Table) {
				state.table = table;
				return proxy;
			},
			innerJoin() {
				return proxy;
			},
			where(condition: unknown) {
				state.where = condition;
				return proxy;
			},
			orderBy() {
				return proxy;
			},
			limit(count: number) {
				state.limit = count;
				return proxy;
			},
			for() {
				return proxy;
			},
			set(values: Record<string, unknown>) {
				state.set = values;
				return proxy;
			},
		};
		const proxy = new Proxy(methods, {
			get(target, prop, receiver) {
				if (prop === "then" || prop === "catch" || prop === "finally") {
					const promise = start();
					const value = Reflect.get(promise, prop, promise);
					return typeof value === "function" ? value.bind(promise) : value;
				}
				return Reflect.get(target, prop, receiver);
			},
		});
		return proxy;
	}

	function executeSelect(state: QueryState) {
		const name = state.table ? getTableName(state.table) : "";
		const { sql, params } = queryText(state.where);
		if (name === "edit_revision") {
			const artifact = artifacts.find((row) => params.includes(row.revisionId));
			return artifact
				? [
						{
							ownerId: artifact.receipt?.ownerId,
							videoId: artifact.videoId,
							revisionId: artifact.revisionId,
							generation: artifact.receipt?.generation,
							sourceId: artifact.receipt?.sourceId,
							metadataSnapshot: {
								downloadArtifact: artifact.receipt,
								durationSeconds: artifact.durationSeconds,
							},
						},
					]
				: [];
		}
		if (name === getTableName(videoPublication)) {
			const videoId = params.find((value) => typeof value === "string");
			const row = artifacts.find(
				(item) => item.videoId === videoId && item.current,
			);
			return row ? [{ currentRevisionId: row.revisionId }] : [];
		}
		if (name === getTableName(revisionOutbox)) {
			if (sql.includes("leaseuntilms")) {
				const nowMs = Math.max(
					0,
					...params.filter(
						(value): value is number => typeof value === "number",
					),
				);
				let due = jobs.filter((job) => {
					const lease = job.payload.leaseUntilMs;
					const notBefore = job.payload.notBeforeMs;
					const leaseOk = typeof lease !== "number" || lease <= nowMs;
					const ready = typeof notBefore !== "number" || notBefore <= nowMs;
					return leaseOk && ready;
				});
				due = [...due].sort((left, right) => left.id - right.id);
				if (state.limit != null) due = due.slice(0, state.limit);
				return due.map((job) => ({
					id: job.id,
					revisionId: job.revisionId,
					videoId: job.videoId,
					job: "download",
					payload: job.payload,
					createdAt: job.createdAt,
				}));
			}
			const id = params.find((value) => typeof value === "number");
			const revisionId = params.find(
				(value) => typeof value === "string" && value !== "download",
			);
			if (typeof revisionId === "string") {
				const job = jobs.find((item) => item.revisionId === revisionId);
				return job ? [{ id: job.id }] : [];
			}
			if (typeof id === "number") {
				const job = jobs.find((item) => item.id === id);
				return job ? [{ id: job.id, payload: job.payload }] : [];
			}
			return [];
		}
		if (name === getTableName(revisionArtifactStatus)) {
			const wantsPending = params.includes("PENDING");
			const wantsFailed = params.includes("FAILED");
			if (!wantsPending && !wantsFailed) {
				return artifacts.filter((row) => params.includes(row.revisionId));
			}
			const numbers = params.filter(
				(value): value is number => typeof value === "number",
			);
			const cooledAt = params
				.map(asTime)
				.find((value): value is number => value != null);
			let rows = artifacts.filter((row) => {
				if (!row.current) return false;
				if (
					sql.includes("not exists") &&
					jobs.some((job) => job.revisionId === row.revisionId)
				) {
					return false;
				}
				if (wantsPending && row.state === "PENDING") return true;
				if (params.includes("READY") && row.state === "READY") {
					return (
						(!row.durabilityStarted || row.attempts < MAX_FAILED_CYCLES) &&
						(cooledAt == null ||
							row.heartbeatAt == null ||
							row.heartbeatAt.getTime() <= cooledAt)
					);
				}
				if (!wantsFailed || row.state !== "FAILED") return false;
				const cyclesOk =
					row.attempts < MAX_FAILED_CYCLES ||
					(numbers.includes(DOWNLOAD_MAX_FAILURES) &&
						row.attempts > DOWNLOAD_MAX_FAILURES);
				const cooled =
					cooledAt == null ||
					row.heartbeatAt == null ||
					row.heartbeatAt.getTime() <= cooledAt;
				return cyclesOk && cooled;
			});
			if (state.limit != null) rows = rows.slice(0, state.limit);
			return rows.map((row) => ({
				revisionId: row.revisionId,
				videoId: row.videoId,
				state: row.state,
				attempts: row.attempts,
			}));
		}
		return [];
	}

	function applyUpdate(table: Table, state: QueryState) {
		const name = getTableName(table);
		const { params } = queryText(state.where);
		const set = state.set ?? {};
		if (name === getTableName(revisionOutbox)) {
			const id = params.find((value) => typeof value === "number");
			const job = jobs.find((item) => item.id === id);
			if (!job || !set.payload || typeof set.payload !== "object") return;
			job.payload = { ...(set.payload as Record<string, unknown>) };
			return;
		}
		if (name !== getTableName(revisionArtifactStatus)) return;
		const revisionId = params.find(
			(value) => typeof value === "string" && value !== "download",
		);
		const row = artifacts.find((item) => item.revisionId === revisionId);
		if (!row) return;
		if (params.includes("FAILED") && row.state !== "FAILED") return;
		if (
			set.state === "PENDING" ||
			set.state === "FAILED" ||
			set.state === "READY"
		) {
			row.state = set.state;
		}
		if (typeof set.attempts === "number") row.attempts = set.attempts;
		if (set.heartbeatAt instanceof Date) row.heartbeatAt = set.heartbeatAt;
	}

	function applyDelete(table: Table, state: QueryState) {
		if (getTableName(table) !== getTableName(revisionOutbox)) return;
		const { params } = queryText(state.where);
		const id = params.find((value) => typeof value === "number");
		const index = jobs.findIndex((job) => job.id === id);
		if (index < 0) return;
		const token = params.find(
			(value) => typeof value === "string" && value.length > 8,
		);
		if (
			typeof token === "string" &&
			jobs[index]?.payload.leaseToken !== token
		) {
			return;
		}
		jobs.splice(index, 1);
	}

	return database;
}

type QueryState = {
	table?: Table;
	where?: unknown;
	limit?: number;
	set?: Record<string, unknown>;
};

describe("revision download exhaustion", () => {
	beforeEach(() => {
		vi.spyOn(console, "error").mockImplementation(() => {});
	});

	it("keeps the duration-scaled lease beyond the worker transfer timeout", async () => {
		const artifact: Artifact = {
			revisionId: "rev-budget",
			videoId: "vid-budget",
			state: "PENDING",
			attempts: 0,
			heartbeatAt: null,
			current: true,
			durationSeconds: 1800,
		};
		const jobs: Job[] = [];
		const database = workerDb([artifact], jobs, []);
		const timeout = vi.spyOn(AbortSignal, "timeout");
		let leaseUntilMs: unknown;
		const requestDownload = vi.fn(async () => {
			leaseUntilMs = jobs[0]?.payload.leaseUntilMs;
			return { status: 202 };
		});
		try {
			await sweepRevisionDownloads(database, {
				now: new Date(1_000_000),
				limit: 1,
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload,
				},
			});
			expect(requestDownload).toHaveBeenCalledOnce();
			expect(leaseUntilMs).toBe(1_000_000 + 3_600_000 + 120_000);
			expect(timeout).toHaveBeenCalledWith(3_600_000);
		} finally {
			timeout.mockRestore();
		}
	});

	it("does not reclaim a failed download until the full backoff after failure", async () => {
		vi.useFakeTimers({ toFake: ["Date"] });
		try {
			const start = 1_000_000;
			const failedAt = start + 3_500;
			const dueAt = failedAt + 2_000;
			vi.setSystemTime(start);
			const artifact: Artifact = {
				revisionId: "rev-backoff",
				videoId: "vid-backoff",
				state: "PENDING",
				attempts: 0,
				heartbeatAt: null,
				current: true,
			};
			const jobs: Job[] = [];
			const database = workerDb([artifact], jobs, []);
			const requestDownload = vi
				.fn(async () => ({ status: 202 }))
				.mockImplementationOnce(async () => {
					vi.setSystemTime(failedAt);
					throw new Error("Download upload retries exhausted");
				});
			const origin = {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload,
			};

			await sweepRevisionDownloads(database, { origin, limit: 2 });
			expect(requestDownload).toHaveBeenCalledOnce();
			expect(jobs[0]?.payload).toMatchObject({
				attempts: 1,
				notBeforeMs: dueAt,
				leaseToken: null,
			});

			vi.setSystemTime(dueAt - 1);
			await sweepRevisionDownloads(database, { origin, limit: 1 });
			expect(requestDownload).toHaveBeenCalledOnce();

			vi.setSystemTime(dueAt);
			await sweepRevisionDownloads(database, { origin, limit: 1 });
			expect(requestDownload).toHaveBeenCalledTimes(2);
		} finally {
			vi.useRealTimers();
		}
	});

	it.each(["PENDING", "READY"] as const)(
		"caps repeated full 202 poll rounds while preserving local %s",
		async (state) => {
			const artifact: Artifact = {
				revisionId: "rev-long",
				videoId: "vid-long",
				state,
				attempts: 0,
				heartbeatAt: null,
				current: true,
			};
			const jobs: Job[] = [];
			const inserted: string[] = [];
			let calls = 0;
			const database = workerDb([artifact], jobs, inserted);
			const origin = {
				prepareRevision: async () => {
					throw new Error("Unexpected prepare");
				},
				selectFrames: async () => {
					throw new Error("Unexpected frame selection");
				},
				fetchArtifact: async () => {
					throw new Error("Unexpected artifact fetch");
				},
				requestDownload: async () => {
					calls += 1;
					return { status: 202, body: "" };
				},
			};

			let now = 1_000_000;
			const rounds = [];
			for (let round = 1; round <= MAX_FAILED_CYCLES; round += 1) {
				for (let poll = 0; poll <= DOWNLOAD_MAX_POLLS; poll += 1) {
					await sweepRevisionDownloads(database, {
						origin,
						now: new Date(now),
						limit: 1,
					});
					now += 5_001;
				}
				const completed = {
					calls,
					state: artifact.state,
					attempts: artifact.attempts,
					jobs: jobs.length,
				};
				await sweepRevisionDownloads(database, {
					origin,
					now: new Date(now),
					limit: 1,
				});
				rounds.push({ ...completed, cooldownJobs: jobs.length });
				now += COOLDOWN_MS;
			}
			for (let tick = 0; tick < 3; tick += 1) {
				await sweepRevisionDownloads(database, {
					origin,
					now: new Date(now),
					limit: 1,
				});
				now += COOLDOWN_MS;
			}
			expect(rounds).toEqual(
				Array.from({ length: MAX_FAILED_CYCLES }, (_, index) => ({
					calls: (index + 1) * (DOWNLOAD_MAX_POLLS + 1),
					state: state === "READY" ? "READY" : "FAILED",
					attempts: index + 1,
					jobs: 0,
					cooldownJobs: 0,
				})),
			);
			expect(inserted).toHaveLength(MAX_FAILED_CYCLES);
			expect(calls).toBe(MAX_FAILED_CYCLES * (DOWNLOAD_MAX_POLLS + 1));
		},
	);

	it("bounds persisted HLS pending backfill without requesting or replacing a READY MP4", async () => {
		const receipt: DownloadReceipt = {
			ownerId: "owner1234",
			videoId: "video1234",
			revisionId: "revision1234",
			generation: 7,
			sourceId: "source1234",
			validation: "verified",
			namespace: Array(4).fill("a".repeat(64)).join("/"),
			bucket: "private",
			key: "owner1234/video1234/private/edited/revision1234/7/export.mp4",
			versionId: "pinned-version",
			sha256: "a".repeat(64),
			size: 123,
		};
		const artifact: Artifact = {
			revisionId: receipt.revisionId,
			videoId: receipt.videoId,
			state: "READY",
			attempts: 0,
			heartbeatAt: null,
			current: true,
			durabilityStarted: true,
			receipt,
		};
		const jobs: Job[] = [];
		const inserted: string[] = [];
		const database = workerDb([artifact], jobs, inserted);
		const requestDownload = vi.fn(async () => ({ status: 202 }));
		const streamArtifact = vi.fn(async () => ({
			status: 202,
			headers: new Headers(),
			body: new Response("").body,
		}));
		const origin = {
			prepareRevision: vi.fn(),
			selectFrames: vi.fn(),
			fetchArtifact: vi.fn(),
			requestDownload,
			streamArtifact,
		};
		let now = 1_000_000;
		for (let round = 1; round <= MAX_FAILED_CYCLES; round++) {
			for (let failure = 0; failure <= DOWNLOAD_MAX_FAILURES; failure++) {
				await sweepRevisionDownloads(database, {
					origin,
					now: new Date(now),
					limit: 1,
				});
				now += 300_001;
			}
			expect(artifact.attempts).toBe(round);
			expect(artifact.state).toBe("READY");
			expect(jobs).toHaveLength(0);
			expect(artifact.receipt).toBe(receipt);
			await sweepRevisionDownloads(database, {
				origin,
				now: new Date(now),
				limit: 1,
			});
			expect(jobs).toHaveLength(0);
			now += COOLDOWN_MS;
		}
		for (let sweep = 0; sweep < 3; sweep++) {
			await sweepRevisionDownloads(database, {
				origin,
				now: new Date(now),
				limit: 1,
			});
			now += COOLDOWN_MS;
		}
		expect(streamArtifact).toHaveBeenCalledTimes(
			MAX_FAILED_CYCLES * (DOWNLOAD_MAX_FAILURES + 1),
		);
		expect(requestDownload).not.toHaveBeenCalled();
		expect(inserted).toHaveLength(MAX_FAILED_CYCLES);
		expect(jobs).toHaveLength(0);
	});
	it("marks outbox exports automatic and skips an origin supersession race", async () => {
		const artifact: Artifact = {
			revisionId: "rev-race",
			videoId: "vid-race",
			state: "PENDING",
			attempts: 0,
			heartbeatAt: null,
			current: true,
		};
		const jobs: Job[] = [
			{
				id: 9,
				revisionId: artifact.revisionId,
				videoId: artifact.videoId,
				createdAt: new Date(0),
				payload: {
					job: "download",
					revisionId: artifact.revisionId,
					videoId: artifact.videoId,
					attempts: DOWNLOAD_MAX_FAILURES,
				},
			},
		];
		const requestDownload = vi.fn(async () => ({ status: 409 }));
		await sweepRevisionDownloads(workerDb([artifact], jobs, []), {
			origin: {
				prepareRevision: vi.fn(),
				selectFrames: vi.fn(),
				fetchArtifact: vi.fn(),
				requestDownload,
			},
			now: new Date(1_000_000),
			limit: 1,
		});
		expect(requestDownload).toHaveBeenCalledWith({
			videoId: artifact.videoId,
			revisionId: artifact.revisionId,
			automatic: true,
			signal: expect.any(AbortSignal),
		});
		expect(jobs).toHaveLength(0);
		expect(artifact.state).toBe("PENDING");
		expect(artifact.attempts).toBe(0);
	});

	it("still marks the artifact FAILED when real origin errors are exhausted", async () => {
		const artifact: Artifact = {
			revisionId: "rev-err",
			videoId: "vid-err",
			state: "PENDING",
			attempts: 0,
			heartbeatAt: null,
			current: true,
		};
		const jobs: Job[] = [
			{
				id: 3,
				revisionId: artifact.revisionId,
				videoId: artifact.videoId,
				createdAt: new Date(0),
				payload: {
					job: "download",
					revisionId: artifact.revisionId,
					videoId: artifact.videoId,
					polls: 1,
					attempts: DOWNLOAD_MAX_FAILURES,
				},
			},
		];
		const database = workerDb([artifact], jobs, []);
		await sweepRevisionDownloads(database, {
			origin: {
				prepareRevision: async () => {
					throw new Error("Unexpected prepare");
				},
				selectFrames: async () => {
					throw new Error("Unexpected frame selection");
				},
				fetchArtifact: async () => {
					throw new Error("Unexpected artifact fetch");
				},
				requestDownload: async () => ({ status: 500, body: "" }),
			},
			now: new Date(5_000),
			limit: 1,
		});
		expect(artifact.state).toBe("FAILED");
		expect(artifact.attempts).toBeLessThan(MAX_FAILED_CYCLES);
		expect(artifact.heartbeatAt).toEqual(new Date(5_000));
		expect(jobs).toHaveLength(0);
		expect(console.error).toHaveBeenCalledWith(
			"cap-revision-download-failed",
			artifact.videoId,
			artifact.revisionId,
			"DownloadAttemptsExhausted",
		);
	});

	it.each([
		[503, false, true],
		[500, false, false],
		[503, true, false],
		[503, false, false, false],
	])(
		"origin %i at exhaustion (earlier real failure: %s) keeps the failed cycle count: %s",
		async (status, hardFailure, kept, busy = true) => {
			const artifact: Artifact = {
				revisionId: "rev-busy",
				videoId: "vid-busy",
				state: "PENDING",
				attempts: MAX_FAILED_CYCLES - 1,
				heartbeatAt: null,
				current: true,
			};
			const jobs: Job[] = [
				{
					id: 4,
					revisionId: artifact.revisionId,
					videoId: artifact.videoId,
					createdAt: new Date(0),
					payload: {
						job: "download",
						revisionId: artifact.revisionId,
						videoId: artifact.videoId,
						polls: 1,
						attempts: DOWNLOAD_MAX_FAILURES,
						hardFailure,
					},
				},
			];
			const database = workerDb([artifact], jobs, []);
			await sweepRevisionDownloads(database, {
				origin: {
					prepareRevision: vi.fn(),
					selectFrames: vi.fn(),
					fetchArtifact: vi.fn(),
					requestDownload: async () => ({
						status,
						busy: busy && status === 503,
					}),
				},
				now: new Date(5_000),
				limit: 1,
			});
			expect(artifact.state).toBe("FAILED");
			// busy (503) must not spend a cycle; real errors (500) must
			expect(artifact.attempts === MAX_FAILED_CYCLES - 1).toBe(kept);
			expect(artifact.heartbeatAt).toEqual(new Date(5_000));
		},
	);
	it("re-enqueues a cooled FAILED current download at most three cycles", async () => {
		const now = new Date(10_000_000);
		const cooled = new Date(now.getTime() - COOLDOWN_MS - 1);
		const recent = new Date(now.getTime() - 60_000);
		const artifacts: Artifact[] = [
			{
				revisionId: "rev-cool",
				videoId: "vid-cool",
				state: "FAILED",
				attempts: 1,
				heartbeatAt: cooled,
				current: true,
			},
			{
				revisionId: "rev-hot",
				videoId: "vid-hot",
				state: "FAILED",
				attempts: 1,
				heartbeatAt: recent,
				current: true,
			},
			{
				revisionId: "rev-capped",
				videoId: "vid-capped",
				state: "FAILED",
				attempts: MAX_FAILED_CYCLES,
				heartbeatAt: cooled,
				current: true,
			},
			{
				revisionId: "rev-legacy",
				videoId: "vid-legacy",
				state: "FAILED",
				attempts: DOWNLOAD_MAX_FAILURES + 1,
				heartbeatAt: cooled,
				current: true,
			},
			{
				revisionId: "rev-old",
				videoId: "vid-old",
				state: "FAILED",
				attempts: 1,
				heartbeatAt: cooled,
				current: false,
			},
		];
		const inserted: string[] = [];
		await sweepRevisionDownloads(workerDb(artifacts, [], inserted), {
			origin: {
				prepareRevision: async () => {
					throw new Error("Unexpected prepare");
				},
				selectFrames: async () => {
					throw new Error("Unexpected frame selection");
				},
				fetchArtifact: async () => {
					throw new Error("Unexpected artifact fetch");
				},
				requestDownload: async () => ({ status: 202, body: "" }),
			},
			now,
			limit: 4,
		});
		expect(inserted.slice().sort()).toEqual(["rev-cool", "rev-legacy"]);
		expect(artifacts.find((row) => row.revisionId === "rev-cool")?.state).toBe(
			"PENDING",
		);
		expect(artifacts.find((row) => row.revisionId === "rev-hot")?.state).toBe(
			"FAILED",
		);
		expect(
			artifacts.find((row) => row.revisionId === "rev-capped")?.state,
		).toBe("FAILED");
	});
});
