import { afterEach, beforeEach, expect, it, vi } from "vitest";

beforeEach(() => {
	vi.resetModules();
	vi.stubGlobal("process", {
		...process,
		env: {
			NODE_ENV: "test",
			DATABASE_URL: "mysql://synthetic.invalid/test",
			WEB_URL: "https://synthetic.invalid",
			NEXTAUTH_SECRET: "synthetic-test-only",
			NEXTAUTH_URL: "https://synthetic.invalid",
			CAP_AWS_BUCKET: "synthetic",
			CAP_AWS_REGION: "synthetic",
		},
	});
});

afterEach(() => vi.unstubAllGlobals());

it.each([undefined, "false"])(
	"keeps speaker labels off for %s",
	async (value) => {
		if (value !== undefined) process.env.CAP_TRANSCRIPT_SPEAKER_LABELS = value;
		const { serverEnv } = await import("../../../../packages/env/server");
		expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS).toBe(false);
	},
);

it("rejects activation until cross-run submission protection is approved", async () => {
	process.env.CAP_TRANSCRIPT_SPEAKER_LABELS = "true";
	vi.spyOn(console, "error").mockImplementation(() => {});
	const { serverEnv } = await import("../../../../packages/env/server");
	expect(() => serverEnv()).toThrow();
});

it("accepts only an exact new-recording canary, not global activation", async () => {
	process.env.CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY =
		"000000000000001/000000000000002/1795555385471";
	const { serverEnv } = await import("../../../../packages/env/server");
	expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY).toBe(
		"000000000000001/000000000000002/1795555385471",
	);
	expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS).toBe(false);
});

it("reads the private selector path without enabling global labels", async () => {
	const key = "CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY_FILE";
	process.env[key] = "relative/selection";
	vi.spyOn(console, "error").mockImplementation(() => {});
	const { serverEnv } = await import("../../../../packages/env/server");
	expect(() => serverEnv()).toThrow();
	process.env[key] = "/private-test/selection";
	expect(serverEnv()[key]).toBe("/private-test/selection");
	expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS).toBe(false);
});

it.each(["*", "owner/*", "000000000000001/000000000000002/not-a-time"])(
	"rejects unbounded canary selection %s",
	async (selection) => {
		process.env.CAP_TRANSCRIPT_SPEAKER_LABELS_CANARY = selection;
		vi.spyOn(console, "error").mockImplementation(() => {});
		const { serverEnv } = await import("../../../../packages/env/server");
		expect(() => serverEnv()).toThrow();
	},
);

it("accepts an exact epoch-ms production cutoff for new recordings", async () => {
	process.env.CAP_TRANSCRIPT_SPEAKER_LABELS_SINCE = "1795933310477";
	const { serverEnv } = await import("../../../../packages/env/server");
	expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS_SINCE).toBe("1795933310477");
	expect(serverEnv().CAP_TRANSCRIPT_SPEAKER_LABELS).toBe(false);
});

it.each(["true", "0", "1795933310", "2026-11-29"])(
	"rejects a non-epoch-ms cutoff %s",
	async (since) => {
		process.env.CAP_TRANSCRIPT_SPEAKER_LABELS_SINCE = since;
		vi.spyOn(console, "error").mockImplementation(() => {});
		const { serverEnv } = await import("../../../../packages/env/server");
		expect(() => serverEnv()).toThrow();
	},
);
