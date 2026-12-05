import { db } from "@cap/database";
import { editRevision, videos } from "@cap/database/schema";
import type { SQL } from "drizzle-orm";
import { MySqlDialect } from "drizzle-orm/mysql-core";
import { describe, expect, it, vi } from "vitest";

vi.mock("@cap/database", () => ({ db: vi.fn() }));

import {
	abortedPrepareShouldFail,
	failUnjoinedInflightPrepare,
	PUBLISH_JOINED_PREPARE,
	trackOriginPrepare,
} from "@/lib/revision-prepare-abort";

describe("aborted prepare", () => {
	it("does not query or update anything before this request allocates", async () => {
		await expect(
			failUnjoinedInflightPrepare({ videoId: "video", revisionId: undefined }),
		).resolves.toEqual({ markedFailed: false, joined: false });
		expect(db).not.toHaveBeenCalled();
	});

	it("scopes the origin check and FAILED update to A while B runs", async () => {
		const dialect = new MySqlDialect();
		const events: string[] = [];
		const select = () => ({
			from: (table: unknown) => ({
				where: (condition: SQL) => {
					const query = dialect.sqlToQuery(condition);
					if (table === editRevision) {
						expect(query.sql).toContain("`revisionId` = ?");
						expect(query.params).toEqual(["rev-a"]);
						return [{ revisionId: "rev-a", state: "PREPARING", error: null }];
					}
					expect(table).toBe(videos);
					return {
						for: async () => {
							events.push("lock-video");
							return [{ id: "video" }];
						},
					};
				},
			}),
		});
		const tx = {
			select,
			update: () => ({
				set: () => ({
					where: async (condition: SQL) => {
						const query = dialect.sqlToQuery(condition);
						expect(query.sql).toContain("`revisionId` = ?");
						expect(query.params).toEqual(["rev-a", PUBLISH_JOINED_PREPARE]);
						events.push("fail-revision");
						return [{ affectedRows: 1 }];
					},
				}),
			}),
		};
		vi.mocked(db).mockReturnValue({
			select,
			transaction: async (run: (transaction: typeof tx) => Promise<unknown>) =>
				run(tx),
		} as unknown as ReturnType<typeof db>);
		const stopB = trackOriginPrepare("rev-b");
		try {
			await expect(
				failUnjoinedInflightPrepare({ videoId: "video", revisionId: "rev-a" }),
			).resolves.toEqual({ markedFailed: true, joined: false });
			expect(events).toEqual(["lock-video", "fail-revision"]);
		} finally {
			stopB();
		}
	});

	it("fails an unjoined in-flight prepare", () => {
		expect(
			abortedPrepareShouldFail({ state: "COMMITTED_INTENT", error: null }),
		).toBe(true);
		expect(abortedPrepareShouldFail({ state: "PREPARING", error: null })).toBe(
			true,
		);
	});

	it("does not fail a prepare a publish has joined", () => {
		expect(
			abortedPrepareShouldFail({
				state: "PREPARING",
				error: PUBLISH_JOINED_PREPARE,
			}),
		).toBe(false);
		expect(
			abortedPrepareShouldFail({
				state: "COMMITTED_INTENT",
				error: PUBLISH_JOINED_PREPARE,
			}),
		).toBe(false);
	});

	it("does not fail a finished or terminal revision", () => {
		for (const state of [
			"READY",
			"PUBLISHING",
			"CURRENT",
			"FAILED",
			"SUPERSEDED",
		]) {
			expect(abortedPrepareShouldFail({ state, error: null })).toBe(false);
		}
	});
});
