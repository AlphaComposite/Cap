import { addAbortSignal, Readable } from "node:stream";
import { GetObjectCommand, HeadObjectCommand } from "@aws-sdk/client-s3";
import { db } from "@cap/database";
import {
	editRevision,
	sourceObject,
	sourceRelocation,
} from "@cap/database/schema";
import { serverEnv } from "@cap/env";
import { and, eq, sql } from "drizzle-orm";
import { DURABLE_MEZZ_FILES, verifiedDurableMezz } from "@/lib/durable-mezz";
import { runtimeS3Client } from "@/lib/instant-finish-source-relocate";
import {
	DOWNLOAD_TRANSFER_MAX_MS,
	verifiedHlsReceipt,
} from "@/lib/revision-download-artifact";
import { readCurrentDownload } from "@/lib/revision-media-grant";

const SHA = /^[a-f0-9]{64}$/;
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const headers = { "Cache-Control": "private, no-store" };
const currentOptions = {
	requireValidReceipt: true,
	includeMetadataIdentity: true,
};

export async function readOriginSourceCache(
	params: URLSearchParams,
	signal: AbortSignal,
) {
	const videoId = params.get("videoId") ?? "";
	const name = params.get("name");
	const versionId = params.get("versionId");
	const sha256 = params.get("sha256");
	const a1Digest = params.get("a1Digest");
	const file = DURABLE_MEZZ_FILES.find((member) => member === name);
	if (
		!/^[A-Za-z0-9_-]{8,64}$/.test(videoId) ||
		[...params.keys()].some((key) => params.getAll(key).length !== 1) ||
		(name === null
			? [...params.keys()].length !== 1
			: [...params.keys()].length !== 5 ||
				(!file && name !== "original.mp4") ||
				!versionId ||
				versionId === "null" ||
				!SHA.test(sha256 ?? "") ||
				!SHA.test(a1Digest ?? ""))
	)
		return new Response(null, { status: 400, headers });

	const database = db();
	const [source] = await database
		.select()
		.from(sourceObject)
		.where(sql`BINARY ${sourceObject.videoId} = BINARY ${videoId}`)
		.limit(1);
	const absent = () => new Response(null, { status: 204, headers });
	if (
		!source ||
		!source.liveKey.startsWith(`private/source/${videoId}/`) ||
		!source.a1Digest ||
		!SHA.test(source.a1Digest) ||
		!SHA.test(source.sha256)
	)
		return absent();
	const mezz = verifiedDurableMezz({ ...source, a1Digest: source.a1Digest });

	if (name !== null) {
		if (
			!mezz ||
			source.sha256 !== sha256 ||
			source.a1Digest !== a1Digest ||
			!versionId
		)
			return absent();
		const artifact = file ? mezz.files[file] : undefined;
		if (artifact && artifact.versionId !== versionId) return absent();
		const transfer = AbortSignal.any([
			signal,
			AbortSignal.timeout(DOWNLOAD_TRANSFER_MAX_MS),
		]);
		const response = await runtimeS3Client().send(
			new GetObjectCommand({
				Bucket: artifact?.bucket ?? serverEnv().CAP_AWS_BUCKET,
				Key: artifact?.key ?? source.liveKey,
				VersionId: versionId,
			}),
			{ abortSignal: transfer },
		);
		const size = response.ContentLength;
		if (
			!(response.Body instanceof Readable) ||
			response.VersionId !== versionId ||
			response.$metadata.httpStatusCode !== 200 ||
			response.ContentRange ||
			size === undefined ||
			!Number.isSafeInteger(size) ||
			size <= 0 ||
			(artifact && size !== artifact.size)
		) {
			if (response.Body instanceof Readable) response.Body.destroy();
			throw new Error("SourceCacheReadIdentityMismatch");
		}
		const stream = addAbortSignal(transfer, response.Body);
		const chunks: AsyncIterator<Uint8Array> = stream[Symbol.asyncIterator]();
		const body = new ReadableStream<Uint8Array>(
			{
				async pull(controller) {
					const chunk = await chunks.next();
					if (chunk.done) controller.close();
					else controller.enqueue(chunk.value);
				},
				cancel() {
					stream.destroy();
				},
			},
			new ByteLengthQueuingStrategy({ highWaterMark: 1024 * 1024 }),
		);
		return new Response(body, {
			headers: {
				...headers,
				"Content-Type": "application/octet-stream",
				"Content-Length": String(size),
			},
		});
	}

	const current = await readCurrentDownload(videoId, database, currentOptions);
	const sourceId = current
		? (JSON.parse(current.sourceId) as { sha256?: unknown } | null)
		: null;
	const currentHls =
		current?.metadataIdentity &&
		SHA.test(current.metadataIdentity) &&
		UUID.test(current.databaseId ?? "") &&
		sourceId?.sha256 === source.sha256 &&
		current.receipt.namespace.split("/")[0] === source.a1Digest &&
		verifiedHlsReceipt(current.receipt, current, current.snapshot)
			? {
					revisionId: current.revisionId,
					generation: current.generation,
					publicationEpoch: current.publicationEpoch,
					policyEpoch: current.policyEpoch,
					ownerId: current.ownerId,
					sourceId: current.sourceId,
					identity: current.metadataIdentity,
					databaseId: current.databaseId,
				}
			: null;
	const base = {
		liveKey: source.liveKey,
		currentHls,
		mezz,
		original: null,
		download: null,
		oldKeys: [] as string[],
	};
	if (!current || !currentHls || !mezz || source.relocationState !== "PURGED")
		return Response.json(base, { headers });
	const openRelocation = await database
		.select({ id: sourceRelocation.id })
		.from(sourceRelocation)
		.where(
			and(
				eq(sourceRelocation.videoId, source.videoId),
				sql`${sourceRelocation.state} NOT IN ('PURGED', 'ABORTED')`,
			),
		)
		.limit(1);
	if (openRelocation.length) return Response.json(base, { headers });
	const [duplicate] = await database
		.select({ key: sourceRelocation.oldKey })
		.from(sourceRelocation)
		.where(
			and(
				eq(sourceRelocation.videoId, source.videoId),
				eq(sourceRelocation.newKey, source.liveKey),
				eq(sourceRelocation.sha256, source.sha256),
				eq(sourceRelocation.state, "PURGED"),
				eq(sourceRelocation.oldKey, `${current.ownerId}/${videoId}/result.mp4`),
				sql`NOT EXISTS (
				SELECT 1 FROM ${editRevision} WHERE ${editRevision.videoId} = ${source.videoId}
				AND (BINARY ${editRevision.sourceId} = BINARY ${sourceRelocation.oldKey}
				OR BINARY JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(${editRevision.sourceId}), ${editRevision.sourceId}, '{}'), '$.key')) = BINARY ${sourceRelocation.oldKey})
			)`,
			),
		)
		.limit(1);
	const client = runtimeS3Client();
	const options = {
		abortSignal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
	};
	const { VersionId, ContentLength, $metadata } = await client.send(
		new HeadObjectCommand({
			Bucket: serverEnv().CAP_AWS_BUCKET,
			Key: source.liveKey,
		}),
		options,
	);
	if (
		$metadata.httpStatusCode !== 200 ||
		!VersionId ||
		VersionId === "null" ||
		ContentLength === undefined ||
		!Number.isSafeInteger(ContentLength) ||
		ContentLength <= 0
	)
		return Response.json(base, { headers });
	await Promise.all(
		Object.values(mezz.files).map(async (artifact) => {
			const head = await client.send(
				new HeadObjectCommand({
					Bucket: artifact.bucket,
					Key: artifact.key,
					VersionId: artifact.versionId,
				}),
				options,
			);
			if (
				head.$metadata.httpStatusCode !== 200 ||
				head.VersionId !== artifact.versionId ||
				head.ContentLength !== artifact.size
			)
				throw new Error("SourceCacheMezzVersionUnavailable");
		}),
	);
	const {
		bucket,
		key,
		versionId: downloadVersion,
		size,
		sha256: downloadSha,
		namespace,
	} = current.receipt;
	let download = null;
	if (key.endsWith(".mp4")) {
		const head = await client
			.send(
				new HeadObjectCommand({
					Bucket: bucket,
					Key: key,
					VersionId: downloadVersion,
				}),
				options,
			)
			.catch(() => undefined);
		if (
			head?.$metadata.httpStatusCode === 200 &&
			head.VersionId === downloadVersion &&
			head.ContentLength === size
		)
			download = {
				versionId: downloadVersion,
				size,
				sha256: downloadSha,
				namespace,
			};
	}
	const again = await readCurrentDownload(videoId, database, currentOptions);
	if (
		!again ||
		again.revisionId !== currentHls.revisionId ||
		again.generation !== currentHls.generation ||
		again.publicationEpoch !== currentHls.publicationEpoch ||
		again.policyEpoch !== currentHls.policyEpoch ||
		again.ownerId !== currentHls.ownerId ||
		again.sourceId !== currentHls.sourceId ||
		again.metadataIdentity !== currentHls.identity ||
		again.databaseId !== currentHls.databaseId ||
		again.receipt.namespace !== current.receipt.namespace ||
		!verifiedHlsReceipt(again.receipt, again, again.snapshot)
	)
		return Response.json({ ...base, currentHls: null }, { headers });

	return Response.json(
		{
			...base,
			original: {
				versionId: VersionId,
				size: ContentLength,
				sha256: source.sha256,
			},
			download,
			oldKeys: duplicate ? [duplicate.key] : [],
		},
		{ headers },
	);
}
