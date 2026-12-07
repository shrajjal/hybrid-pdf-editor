import type { AnnotationId, AssetId, PageId, SourceId } from "../types/ids";

// crypto.randomUUID() needs a secure context: https or localhost, which covers dev and Docker.
const uuid = (): string => crypto.randomUUID();

export const newWorkspaceId = (): string => uuid();
export const newPageId = (): PageId => uuid() as PageId;
export const newSourceId = (): SourceId => uuid() as SourceId;
export const newAnnotationId = (): AnnotationId => uuid() as AnnotationId;
export const newAssetId = (): AssetId => uuid() as AssetId;
