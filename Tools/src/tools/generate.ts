/**
 * Generative bridges — image-to-3D via external backends.
 */

import { z } from "zod";
import type { McpServer } from "@modelcontextprotocol/server";

import { passthroughPost, registerTools } from "../tool-helpers.js";

export function registerGenerateTools(server: McpServer): void {
  registerTools(server, [
    {
      name: "generate_image_to_3d",
      description:
        "Generate and import a mesh from a JPEG, PNG or WebP reference image using Meshy. Requires BLENDER_AGENT_IMG23D_BACKEND=meshy and BLENDER_AGENT_IMG23D_KEY or MESHY_API_KEY in Blender's environment. Sends the image to Meshy using your API credits and returns imported object names.",
      inputSchema: {
        imagePath: z.string().describe("Path to the reference image."),
        name: z.string().optional().describe("Name for the generated object."),
        targetPolycount: z.number().int().positive().optional().describe("Desired triangle count after remeshing (100 to 300000)."),
        removeBackground: z.boolean().optional().describe("Request background removal. Meshy does not support this option."),
        importInto: z.string().optional().describe("Collection to import the result into."),
      },
      handler: passthroughPost("/generate/image_to_3d", { timeoutMs: 900_000 }),
    },
  ]);
}
