import { type NextRequest, NextResponse } from "next/server";
import { failUnjoinedInflightPrepare } from "@/lib/revision-prepare-abort";
import { RevisionPublicationError } from "@/lib/revision-publication";
import {
	parseRevisionRouteBody,
	prepareOwnerRevision,
} from "@/lib/revision-publish";
import { revisionRouteDenial } from "@/lib/revision-route-guard";

export const dynamic = "force-dynamic";

function revisionRouteError(error: unknown) {
	if (error instanceof RevisionPublicationError) {
		return NextResponse.json(
			{ error: error.message },
			{ status: error.status },
		);
	}
	return NextResponse.json(
		{ error: "Revision request failed" },
		{ status: 500 },
	);
}

export async function POST(request: NextRequest) {
	const denied = revisionRouteDenial(request);
	if (denied) return denied;
	let body: unknown;
	try {
		body = await request.json();
	} catch {
		return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
	}
	const input = parseRevisionRouteBody(body);
	if (!input) {
		return NextResponse.json(
			{ error: "Invalid revision request" },
			{ status: 400 },
		);
	}
	const originAbort = new AbortController();
	let revisionId: string | undefined;
	let allocating = false;
	let resolveAllocation!: () => void;
	const allocationKnown = new Promise<void>((resolve) => {
		resolveAllocation = resolve;
	});
	const aborted = new Promise<"aborted">((resolve) => {
		const abort = () => {
			if (!allocating) originAbort.abort();
			resolve("aborted");
		};
		if (request.signal.aborted) {
			abort();
			return;
		}
		request.signal.addEventListener("abort", abort, { once: true });
	});
	const prepared = prepareOwnerRevision(input, {
		signal: originAbort.signal,
		beforeAllocate: () => {
			allocating = true;
		},
		onAllocated: async (allocated) => {
			revisionId = allocated.revisionId;
			resolveAllocation();
		},
	});
	void prepared.then(resolveAllocation, resolveAllocation);
	try {
		const winner = await Promise.race([
			prepared.then((value) => ({ kind: "prepared" as const, value })),
			aborted.then(() => ({ kind: "aborted" as const })),
		]);
		if (winner.kind === "aborted" || request.signal.aborted) {
			// A committed allocation can be joined before onAllocated reports its ID.
			if (allocating) await allocationKnown;
			const decision = await failUnjoinedInflightPrepare({
				videoId: input.videoId,
				revisionId,
			});
			if (!decision.joined) originAbort.abort();
			if (decision.markedFailed) {
				return NextResponse.json({ error: "Prepare aborted" }, { status: 499 });
			}
			const value = winner.kind === "prepared" ? winner.value : await prepared;
			if (!decision.joined) {
				const after = await failUnjoinedInflightPrepare({
					videoId: input.videoId,
					revisionId: value.revisionId,
				});
				if (after.markedFailed) {
					return NextResponse.json(
						{ error: "Prepare aborted" },
						{ status: 499 },
					);
				}
			}
			return NextResponse.json({
				revisionId: value.revisionId,
				generation: value.generation,
			});
		}
		return NextResponse.json({
			revisionId: winner.value.revisionId,
			generation: winner.value.generation,
		});
	} catch (error) {
		if (error instanceof RevisionPublicationError && error.status === 409) {
			console.warn("[revision/prepare] conflict", {
				videoId: input.videoId,
				message: error.message,
			});
		}
		if (request.signal.aborted) {
			if (allocating) await allocationKnown;
			const decision = await failUnjoinedInflightPrepare({
				videoId: input.videoId,
				revisionId,
			});
			if (!decision.joined) originAbort.abort();
			if (decision.markedFailed) {
				return NextResponse.json({ error: "Prepare aborted" }, { status: 499 });
			}
		}
		return revisionRouteError(error);
	}
}
