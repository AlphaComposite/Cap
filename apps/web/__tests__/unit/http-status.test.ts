import { expect, it } from "vitest";
import { isTransientHttpStatus } from "@/lib/http-status";

it.each([408, 429, 500, 502, 503, 599])("retries HTTP %s", (status) => {
	expect(isTransientHttpStatus(status)).toBe(true);
});

it.each([200, 301, 400, 401, 403, 404, 409, 422, 499, 600])(
	"does not retry HTTP %s",
	(status) => {
		expect(isTransientHttpStatus(status)).toBe(false);
	},
);
