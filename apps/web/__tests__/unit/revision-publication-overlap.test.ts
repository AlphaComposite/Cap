import { fail } from "node:assert/strict";
import { db } from "@cap/database";
import {
	comments,
	editIntent,
	editRevision,
	sourceObject,
	sourceRelocation,
	videoEdits,
	videoPublication,
	videos,
} from "@cap/database/schema";
import { MySqlDialect } from "drizzle-orm/mysql-core";
import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("@cap/env", () => ({
	buildEnv: { NEXT_PUBLIC_WEB_URL: "http://localhost:3000" },
	serverEnv: () => ({ NEXTAUTH_SECRET: "publication-overlap-test-secret" }),
}));
vi.mock("@cap/database", () => ({ db: vi.fn() }));
vi.mock("@/lib/revision-media-grant", () => ({ bumpPolicyEpoch: vi.fn() }));
const prepareOwnerRevision = vi.hoisted(() => vi.fn<typeof prepareOwner>());
vi.mock("@/lib/revision-route-guard", () => ({
	revisionRouteDenial: () => null,
}));
vi.mock("@/lib/revision-publish", () => ({
	parseRevisionRouteBody: (body: unknown) => body,
	prepareOwnerRevision,
}));

import { POST } from "@/app/api/video/revision/prepare/route";
import {
	EDIT_TRANSCRIPT_VERSION,
	serializeEditTranscript,
} from "@/lib/edit-transcript";
import { encryptEditTranscriptObject } from "@/lib/edit-transcript-storage";
import { snapsCoveringRanges } from "@/lib/revision-duration-check";
import { signOriginAttestation } from "@/lib/revision-media-token";
import {
	originPrepareIsRunning,
	PUBLISH_JOINED_PREPARE,
} from "@/lib/revision-prepare-abort";
import {
	allocateRevision,
	finishInventoryProbe,
	type PublishRevisionDeps,
	prepareInstantFinishRevision,
	publishInstantFinishRevision,
} from "@/lib/revision-publication";
import type { OriginClient } from "@/lib/revision-publication-origin";
import type { prepareOwnerRevision as prepareOwner } from "@/lib/revision-publish";
import { untouchedEditorSpec } from "@/lib/source-prepare";

function deferred() {
	let resolve!: () => void;
	const promise = new Promise<void>((done) => {
		resolve = done;
	});
	return { promise, resolve };
}

function fixture() {
	vi.stubEnv(
		"REVISION_ORIGIN_SERVICE_SECRET",
		"publication-overlap-origin-secret-32",
	);
	const spec = {
		...untouchedEditorSpec(10),
		manualKeepRanges: [
			{ start: 0, end: 4 },
			{ start: 6, end: 9 },
		],
		keepRanges: [
			{ start: 0, end: 4 },
			{ start: 6, end: 9 },
		],
	};
	type FixtureRow = Record<string, unknown> & {
		metadataSnapshot?: typeof editRevision.$inferSelect.metadataSnapshot;
	};
	const rows = new Map<unknown, FixtureRow[]>([
		[videos, [{ id: "video", ownerId: "owner", metadata: {} }]],
		[
			videoPublication,
			[
				{
					videoId: "video",
					generation: 0,
					draftSession: "A",
					latestDraftVersion: 0,
					currentRevisionId: null,
					currentGeneration: null,
					publicationEpoch: 0,
					policyEpoch: 0,
				},
			],
		],
		[
			sourceObject,
			[
				{
					liveKey: "private/source/video/original",
					sha256: "a".repeat(64),
					codec: "h264",
					timebase: "1/1000",
					frameMode: "cfr",
					a1Digest: "b".repeat(64),
					indexId: "index",
					warmExpiresAt: new Date("2099-01-01"),
				},
			],
		],
		[
			sourceRelocation,
			[{ newKey: "private/source/video/original", state: "PURGED" }],
		],
		[editIntent, []],
		[editRevision, []],
		[videoEdits, []],
		[comments, []],
	]);
	const transaction = {
		select: () => ({
			from: (table: unknown) => {
				const result = rows.get(table) ?? [];
				return Object.assign(Promise.resolve(result), {
					where: () =>
						Object.assign(Promise.resolve(result), { for: async () => result }),
				});
			},
		}),
		insert: (table: unknown) => ({
			values: (value: FixtureRow) => {
				const existing = rows.get(table) ?? [];
				if (table !== videoPublication)
					rows.set(table, [...existing, { ...value }]);
				return Object.assign(Promise.resolve(), {
					onDuplicateKeyUpdate: async () => undefined,
				});
			},
		}),
		update: (table: unknown) => ({
			set: (value: FixtureRow) => ({
				where: async () => {
					for (const row of rows.get(table) ?? []) Object.assign(row, value);
					return [{ affectedRows: 1 }];
				},
			}),
		}),
	};
	const database = {
		...transaction,
		transaction: async <T>(
			run: (tx: typeof transaction) => Promise<T>,
		): Promise<T> => run(transaction),
	};
	const selectFrames = vi.fn<OriginClient["selectFrames"]>(async (body) => ({
		...body,
		keepIndexes: [0],
		keepRanges: [body.keepRanges[0] ?? fail("Missing keep range")],
	}));
	const prepareRevision = vi.fn<OriginClient["prepareRevision"]>(
		async (body) => {
			const snap = snapsCoveringRanges(body.keepRanges, 1000);
			const attestation = {
				attestationVersion: 2 as const,
				segmentPlanVersion: 3,
				ready: true,
				decoded: true,
				decodedFrames: 1,
				seg0DecodedFrames: 1,
				playlistHasEndList: true as const,
				intentId: body.intentId,
				initSha256: "c".repeat(64),
				seg0Sha256: "d".repeat(64),
				playlistDurationSeconds: snap.durationSeconds,
				...snap,
			};
			const attestationBody = `${JSON.stringify(attestation)}\n`;
			return {
				...attestation,
				attestationBody,
				attestationMac: signOriginAttestation(attestationBody),
			};
		},
	);
	const origin: OriginClient = {
		selectFrames,
		prepareRevision,
		fetchArtifact: vi.fn(),
	};
	const input = {
		videoId: "video",
		editSpec: spec,
		baseGeneration: 0,
		draftVersion: 1,
		draftSession: "A",
	};
	return { database, rows, origin, input };
}

const transcript = encryptEditTranscriptObject(
	serializeEditTranscript({
		version: EDIT_TRANSCRIPT_VERSION,
		speechModelUsed: "test",
		durationMs: 10000,
		languageCode: "en",
		words: [
			{
				id: "kept",
				text: "kept",
				startMs: 1000,
				endMs: 1500,
				confidence: 1,
				speaker: null,
				channel: null,
			},
			{
				id: "omitted",
				text: "omitted",
				startMs: 7000,
				endMs: 7500,
				confidence: 1,
				speaker: null,
				channel: null,
			},
		],
	}),
	"owner",
	"video",
);

afterEach(() => {
	vi.unstubAllEnvs();
	delete finishInventoryProbe.listPrefix;
	delete finishInventoryProbe.getObject;
});

describe("publication independent transcript read", () => {
	it.each([
		"committed-joined",
		"committed-unjoined",
		"allocating-joined",
		"before-allocation",
	])(
		"cancels origin only before allocation or after the scoped join decision (%s)",
		async (phase) => {
			const { database, rows, origin, input } = fixture();
			finishInventoryProbe.getObject = async () => transcript;
			finishInventoryProbe.listPrefix = async () => [];
			const reachedGate = deferred();
			const releaseGate = deferred();
			const releaseCommit = deferred();
			const committed = deferred();
			const runTransaction = database.transaction.bind(database);
			let held = false;
			let transactions = 0;
			database.transaction = async (run) => {
				transactions++;
				if (phase === "allocating-joined" && transactions === 3) {
					reachedGate.resolve();
					await releaseCommit.promise;
				}
				const result = await runTransaction(run);
				if (
					phase !== "before-allocation" &&
					!held &&
					rows.get(editRevision)?.[0]?.state === "COMMITTED_INTENT"
				) {
					held = true;
					committed.resolve();
					reachedGate.resolve();
					await releaseGate.promise;
				}
				return result;
			};
			const selectFrames = origin.selectFrames;
			if (phase === "before-allocation") {
				origin.selectFrames = async (body) => {
					reachedGate.resolve();
					await Promise.race([
						releaseGate.promise,
						new Promise<never>((_resolve, reject) => {
							originSignal?.addEventListener(
								"abort",
								() =>
									reject(
										new DOMException(
											"This operation was aborted",
											"AbortError",
										),
									),
								{ once: true },
							);
						}),
					]);
					return selectFrames(body);
				};
			}
			const dialect = new MySqlDialect();
			vi.mocked(db).mockReturnValue({
				...database,
				transaction: (run: Parameters<typeof database.transaction>[0]) =>
					runTransaction((tx) =>
						run({
							...tx,
							update: (table) => ({
								set: (value) => ({
									where: async () => {
										const row = rows.get(editRevision)?.[0];
										if (
											table !== editRevision ||
											!row ||
											(row.state !== "COMMITTED_INTENT" &&
												row.state !== "PREPARING") ||
											row.error === PUBLISH_JOINED_PREPARE
										)
											return [{ affectedRows: 0 }];
										return tx.update(table).set(value).where();
									},
								}),
							}),
						}),
					),
				select: () => ({
					from: (table: unknown) => ({
						where: async (
							condition: Parameters<typeof dialect.sqlToQuery>[0],
						) => {
							const selected = rows.get(table) ?? [];
							return dialect
								.sqlToQuery(condition)
								.sql.includes("in ('COMMITTED_INTENT','PREPARING')")
								? selected.filter(
										(row) =>
											row.state === "COMMITTED_INTENT" ||
											row.state === "PREPARING",
									)
								: selected;
						},
					}),
				}),
			} as unknown as ReturnType<typeof db>);
			const onAllocated =
				vi.fn<NonNullable<PublishRevisionDeps["onAllocated"]>>();
			const produce = origin.prepareRevision;
			let originSignal: AbortSignal | undefined;
			prepareOwnerRevision.mockImplementation((_input, options) => {
				const signal = options?.signal ?? fail("Missing origin signal");
				originSignal = signal;
				return prepareInstantFinishRevision(database, input, {
					origin: {
						...origin,
						signal,
						prepareRevision: (body) => {
							signal.throwIfAborted();
							return produce(body);
						},
					},
					randomRevisionId: () => "revision",
					beforeAllocate: options?.beforeAllocate,
					onAllocated: async (allocated) => {
						await onAllocated(allocated);
						await options?.onAllocated?.(allocated);
					},
				});
			});
			const controller = new AbortController();
			const pending = POST(
				new NextRequest("http://localhost:3000/api/video/revision/prepare", {
					method: "POST",
					headers: { "content-type": "application/json" },
					body: JSON.stringify(input),
					signal: controller.signal,
				}),
			);
			try {
				await Promise.race([
					reachedGate.promise,
					pending.then(() => fail("Prepare settled before gate")),
				]);
				expect(onAllocated).not.toHaveBeenCalled();
				if (phase === "allocating-joined") {
					expect(rows.get(editRevision)).toEqual([]);
					controller.abort();
					await new Promise<void>((resolve) => setImmediate(resolve));
					expect(originSignal?.aborted).toBe(false);
					releaseCommit.resolve();
					await committed.promise;
				}
				const row = rows.get(editRevision)?.[0];
				expect(row?.state).toBe(
					phase === "before-allocation" ? undefined : "COMMITTED_INTENT",
				);
				if (phase === "committed-joined" || phase === "allocating-joined") {
					const joined = await runTransaction((tx) =>
						allocateRevision(
							tx as never,
							{ ...input, baseGeneration: 1 },
							rows.get(editIntent)?.[0]?.canonicalSpec as typeof input.editSpec,
							new Date(),
							() => fail("Done should join the existing revision"),
						),
					);
					expect(joined).toMatchObject({ join: true, revisionId: "revision" });
					expect(row?.error).toBe(PUBLISH_JOINED_PREPARE);
				}
				controller.abort();
				if (phase === "before-allocation") {
					expect(originSignal?.aborted).toBe(true);
					const response = await pending;
					expect(response.status).toBe(409);
					await expect(response.json()).resolves.toEqual({
						error: "This operation was aborted",
					});
					expect(rows.get(editRevision)).toEqual([]);
					expect(rows.get(editIntent)).toEqual([]);
					expect(rows.get(videoPublication)?.[0]?.generation).toBe(0);
					expect(onAllocated).not.toHaveBeenCalled();
					expect(selectFrames).not.toHaveBeenCalled();
					expect(origin.prepareRevision).not.toHaveBeenCalled();
					return;
				}
				await new Promise<void>((resolve) => setImmediate(resolve));
				const abortedBeforeNotification = originSignal?.aborted;
				expect(onAllocated).not.toHaveBeenCalled();
				releaseGate.resolve();
				const response = await pending;
				const joined =
					phase === "committed-joined" || phase === "allocating-joined";
				expect.soft(response.status).toBe(joined ? 200 : 499);
				expect
					.soft(rows.get(editRevision)?.[0]?.state)
					.toBe(joined ? "READY" : "SUPERSEDED");
				expect.soft(abortedBeforeNotification).toBe(false);
				expect.soft(originSignal?.aborted).toBe(!joined);
				expect(onAllocated).toHaveBeenCalledOnce();
			} finally {
				releaseCommit.resolve();
				releaseGate.resolve();
				await pending;
			}
		},
	);

	it.each(["already-aborted", "expiry", "before-allocate"])(
		"does not allocate when cancellation is pending at the allocation boundary (%s)",
		async (phase) => {
			const { database, rows, origin, input } = fixture();
			finishInventoryProbe.getObject = async () => transcript;
			finishInventoryProbe.listPrefix = async () => [];
			const controller = new AbortController();
			if (phase === "already-aborted") controller.abort();
			const update = database.update;
			database.update = (table) => ({
				set: (value) => ({
					where: async () => {
						const result = await update(table).set(value).where();
						if (phase === "expiry" && value.state === "EXPIRED")
							controller.abort();
						return result;
					},
				}),
			});
			const beforeAllocate = vi.fn(() => {
				if (phase === "before-allocate") controller.abort();
			});
			const randomRevisionId = vi.fn(() => "revision");
			const transaction = vi.spyOn(database, "transaction");
			await expect(
				prepareInstantFinishRevision(database, input, {
					origin: { ...origin, signal: controller.signal },
					beforeAllocate,
					randomRevisionId,
				}),
			).rejects.toMatchObject({ status: 499, message: "Prepare aborted" });
			expect(beforeAllocate).toHaveBeenCalledOnce();
			expect(transaction).toHaveBeenCalledTimes(2);
			expect(randomRevisionId).not.toHaveBeenCalled();
			expect(rows.get(editRevision)).toEqual([]);
			expect(rows.get(editIntent)).toEqual([]);
			expect(rows.get(videoPublication)?.[0]?.generation).toBe(0);
			expect(origin.prepareRevision).not.toHaveBeenCalled();
		},
	);

	it("reports its committed allocation before preparing origin bytes", async () => {
		const { database, rows, origin, input } = fixture();
		finishInventoryProbe.getObject = async () => transcript;
		finishInventoryProbe.listPrefix = async () => [];
		const onAllocated = vi.fn<NonNullable<PublishRevisionDeps["onAllocated"]>>(
			async (allocated) => {
				expect(allocated.revisionId).toBe("revision");
				expect(rows.get(editRevision)?.[0]?.state).toBe("COMMITTED_INTENT");
				expect(originPrepareIsRunning(allocated.revisionId)).toBe(true);
				expect(origin.prepareRevision).not.toHaveBeenCalled();
			},
		);
		await prepareInstantFinishRevision(database, input, {
			origin,
			randomRevisionId: () => "revision",
			onAllocated,
		});
		expect(onAllocated).toHaveBeenCalledOnce();
		expect(originPrepareIsRunning("revision")).toBe(false);
	});

	it.each([
		[
			new DOMException("This operation was aborted", "AbortError"),
			true,
			"SUPERSEDED",
		],
		[
			new DOMException("This operation was aborted", "AbortError"),
			false,
			"FAILED",
		],
		[
			new DOMException("This operation was aborted", "AbortError"),
			undefined,
			"FAILED",
		],
		[
			new Error("transport", {
				cause: new DOMException("aborted", "AbortError"),
			}),
			false,
			"FAILED",
		],
		[new Error("encoder failed"), true, "FAILED"],
		[new Error("encoder failed"), false, "FAILED"],
	])(
		"retains only causally linked cancellation separately from failure (%#)",
		async (error, aborted, state) => {
			const { database, rows, origin, input } = fixture();
			const controller = new AbortController();
			if (aborted !== undefined)
				Object.assign(origin, { signal: controller.signal });
			finishInventoryProbe.getObject = async () => transcript;
			finishInventoryProbe.listPrefix = async () => [];
			vi.mocked(origin.prepareRevision).mockImplementationOnce(async () => {
				if (aborted) controller.abort();
				throw error;
			});
			await expect(
				prepareInstantFinishRevision(database, input, {
					origin,
					randomRevisionId: () => "revision",
				}),
			).rejects.toThrow();
			expect(rows.get(editRevision)?.[0]?.state).toBe(state);
			expect(rows.get(videoPublication)?.[0]?.currentRevisionId).toBeNull();
		},
	);
	it("allocates the sealed revision while the independent transcript read is pending", async () => {
		const { database, rows, origin, input } = fixture();
		const read = deferred();
		finishInventoryProbe.listPrefix = async () => [];
		finishInventoryProbe.getObject = async () => {
			await read.promise;
			return transcript;
		};
		const pending = publishInstantFinishRevision(database, input, {
			origin,
			randomRevisionId: () => "revision",
		});
		try {
			await vi.waitFor(() =>
				expect(rows.get(editRevision)?.[0]?.state).toBe("PREPARING"),
			);
			expect(origin.prepareRevision).not.toHaveBeenCalled();
			expect(rows.get(videoPublication)?.[0]?.currentRevisionId).toBeNull();
		} finally {
			read.resolve();
			await pending;
		}
		expect(origin.prepareRevision).toHaveBeenCalledOnce();
		expect(rows.get(editRevision)?.[0]?.state).toBe("CURRENT");
	});
	it.each([publishInstantFinishRevision])(
		"overlaps the read with canonicalization, but prepares only the sealed spec (%#)",
		async (publish) => {
			const { database, rows, origin, input } = fixture();
			const inventory = deferred();
			const getObject = vi.fn(async () => transcript);
			finishInventoryProbe.getObject = getObject;
			finishInventoryProbe.listPrefix = async () => {
				await inventory.promise;
				return [];
			};
			const pending = publish(database, input, {
				origin,
				randomRevisionId: () => "revision",
			});
			try {
				await vi.waitFor(() => expect(getObject).toHaveBeenCalledOnce(), {
					timeout: 1000,
				});
				expect(origin.selectFrames).not.toHaveBeenCalled();
				expect(origin.prepareRevision).not.toHaveBeenCalled();
				expect(rows.get(videoPublication)?.[0]?.currentRevisionId).toBeNull();
			} finally {
				inventory.resolve();
				await pending;
			}
			const [body] =
				vi.mocked(origin.prepareRevision).mock.calls[0] ??
				fail("prepareRevision was not called");
			expect(body.keepRanges).toEqual([{ start: 0, end: 4 }]);
			expect(body.editSpec.keepRanges).toEqual(body.keepRanges);
			expect(body.captionsVtt).toContain("kept");
			expect(body.captionsVtt).not.toContain("omitted");
			expect(getObject).toHaveBeenCalledOnce();
		},
	);

	it("keeps READY captions tied to the prepared snapshot without preparing again", async () => {
		const { database, rows, origin, input } = fixture();
		finishInventoryProbe.getObject = async () => transcript;
		finishInventoryProbe.listPrefix = async () => [];
		const prepared = await prepareInstantFinishRevision(database, input, {
			origin,
			randomRevisionId: () => "revision",
		});
		const captions = rows.get(editRevision)?.[0]?.metadataSnapshot?.captionsVtt;
		expect(captions).toContain("kept");
		finishInventoryProbe.getObject = async () => null;
		await expect(
			publishInstantFinishRevision(database, input, { origin }),
		).resolves.toEqual(prepared);
		expect(origin.prepareRevision).toHaveBeenCalledOnce();
		expect(rows.get(editRevision)?.[0]?.state).toBe("CURRENT");
		expect(rows.get(editRevision)?.[0]?.metadataSnapshot?.captionsVtt).toBe(
			captions,
		);
	});

	it("does not prepare or publish when the concurrent inventory gate fails", async () => {
		const { database, rows, origin, input } = fixture();
		const inventory = deferred();
		const getObject = vi.fn(async () => transcript);
		finishInventoryProbe.getObject = getObject;
		finishInventoryProbe.listPrefix = async (prefix) => {
			await inventory.promise;
			return [`${prefix}result.mp4`];
		};
		const pending = publishInstantFinishRevision(database, input, { origin });
		const rejected = expect(pending).rejects.toThrow();
		try {
			await vi.waitFor(() => expect(getObject).toHaveBeenCalledOnce(), {
				timeout: 1000,
			});
		} finally {
			inventory.resolve();
			await rejected;
		}
		expect(origin.prepareRevision).not.toHaveBeenCalled();
		expect(rows.get(editRevision)).toEqual([]);
		expect(rows.get(videoPublication)?.[0]?.currentRevisionId).toBeNull();
	});
});
