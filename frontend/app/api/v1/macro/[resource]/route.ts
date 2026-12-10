import { ApiV1Error } from "@/lib/api-v1/errors";
import { apiError } from "@/lib/api-v1/http";
import { macroApiResponse } from "@/lib/macro/api";
import { MACRO_RESOURCES, type MacroResource } from "@/lib/macro/query";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request, { params }: { params: Promise<{ resource: string }> }) {
  const { resource } = await params;
  if (!MACRO_RESOURCES.some((name) => name === resource)) {
    return apiError(new ApiV1Error(404, "INVALID_PARAMETER", "Unknown macro resource."));
  }
  return macroApiResponse(request, resource as MacroResource);
}
