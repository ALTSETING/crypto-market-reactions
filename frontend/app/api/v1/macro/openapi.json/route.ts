import { apiDocument } from "@/lib/api-v1/http";
import { MACRO_OPENAPI_SCHEMA } from "@/lib/macro/openapi";

export function GET() {
  return apiDocument(MACRO_OPENAPI_SCHEMA, "public, max-age=300");
}
