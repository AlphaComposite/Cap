import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/instant-finish-source-relocate", () => ({
	runtimeS3Client: vi.fn(),
}));
vi.mock("@cap/env", () => ({ serverEnv: () => ({}) }));

import { downloadTransferMs } from "@/lib/revision-download-artifact";
import {
	ENCODER_PROFILE,
	encoderProfileHash,
	intentIdFor,
} from "@/lib/revision-publication-metadata";

describe("revision download budgets", () => {
	it.each([
		undefined,
		null,
		-1,
		0,
		Number.NaN,
		Number.POSITIVE_INFINITY,
		"3600",
	])("uses the ten minute floor for invalid duration %s", (duration) => {
		expect(downloadTransferMs(duration)).toBe(600_000);
	});
	it.each([
		[60, 600_000],
		[1800, 3_600_000],
		[4500, 7_200_000],
		[100_000, 7_200_000],
	])(
		"scales %s seconds within the floor and two hour ceiling",
		(duration, expected) => {
			expect(downloadTransferMs(duration)).toBe(expected);
		},
	);
});

describe("new edited encoding profile", () => {
	it("allocates a distinct intent and profile hash for CRF23 without mutating CRF18", () => {
		const legacy = { ...ENCODER_PROFILE, crf: 18 };
		const input = {
			sourceId: "source",
			spec: {
				version: 2 as const,
				sourceDuration: 60,
				keepRanges: [{ start: 0, end: 60 }],
				manualKeepRanges: [{ start: 0, end: 60 }],
				autoCuts: {
					silence: {
						enabled: false,
						ranges: [],
						thresholdMs: 800,
						padMs: 150,
						removedMs: 0,
						gapCount: 0,
					},
					fillers: {
						enabled: false,
						ranges: [],
						mode: "ums" as const,
						padMs: 80,
						removedCount: 0,
						skippedCount: 0,
					},
				},
			},
			mappingVersion: 1,
		};
		expect(ENCODER_PROFILE.crf).toBe(23);
		expect(ENCODER_PROFILE.preset).toBe("veryfast");
		expect(encoderProfileHash()).not.toBe(encoderProfileHash(legacy));
		expect(intentIdFor({ ...input, profile: ENCODER_PROFILE })).not.toBe(
			intentIdFor({ ...input, profile: legacy }),
		);
		expect(legacy.crf).toBe(18);
	});
});
