import {
  captionOf,
  fieldOf,
  groupModels,
  heardWords,
  type ImageModel,
  imageBody,
  localForm,
  localSettings,
  maxImages,
  mediaFromPath,
  type MediaItem,
  offer,
  progressWords,
  referenceRange,
  sizeWords,
  type SpeechModel,
  speechFormats,
  statusWords,
  voiceLabel,
  whereItRuns,
} from "./media";

const model = (over: Partial<ImageModel>): ImageModel => ({
  id: "openrouter/flux",
  account: "openrouter",
  provider: "OpenRouter",
  locality: "external",
  ready: true,
  onDemand: false,
  maxImages: 1,
  qualities: [],
  backgrounds: [],
  outputFormats: ["png", "jpeg"],
  minReferences: 0,
  maxReferences: 4,
  edits: true,
  ...over,
});

it("reads a media address, and nothing else", () => {
  expect(mediaFromPath("/media/images")).toEqual({ door: "images", id: null });
  expect(mediaFromPath("/media/images/abc_1-2")).toEqual({ door: "images", id: "abc_1-2" });
  expect(mediaFromPath("/media/sculpture")).toBeNull();
  expect(mediaFromPath("/chats/abc")).toBeNull();
});

it("offers a listed setting as a list, a null one as free text, and an empty one not at all", () => {
  expect(offer(["auto", "low", "high"])).toEqual({ kind: "list", values: ["low", "high"] });
  expect(offer(null)).toEqual({ kind: "free" });
  expect(offer([])).toEqual({ kind: "none" });
  expect(offer(["auto"])).toEqual({ kind: "none" });
});

it("bounds how many and how many references by the listing", () => {
  expect(maxImages(model({ maxImages: 1 }))).toBe(1);
  expect(maxImages(model({ maxImages: 10 }))).toBe(10);
  expect(maxImages(model({ maxImages: null }))).toBe(10);
  expect(referenceRange(model({}))).toEqual([0, 4]);
  expect(referenceRange(model({ minReferences: 1, maxReferences: null }))).toEqual([1, 16]);
  expect(referenceRange(model({ maxReferences: 0, edits: false }))).toEqual([0, 0]);
});

it("says where a model runs, naming the account rather than claiming a charge", () => {
  expect(whereItRuns(model({}))).toBe(
    "Runs on OpenRouter (openrouter), outside your machines. Any charge goes to that account.",
  );
  expect(whereItRuns(model({ locality: "local" }))).toBe("Runs on your own machines.");
  expect(whereItRuns(model({ locality: "unknown" }))).toMatch(/cannot tell/);
});

it("groups models by account, your own machines first, and finds by name", () => {
  const groups = groupModels([
    model({ id: "openrouter/b" }),
    model({ id: "oai/a", provider: "OpenAI", account: "oai" }),
    model({ id: "local-sd", locality: "local", provider: null, account: null }),
  ]);
  expect(groups.map((g) => g.label)).toEqual(["On your machines", "OpenAI", "OpenRouter"]);
  expect(
    groupModels([model({ id: "x/flux" }), model({ id: "x/mini" })], "MIN")[0]!.models,
  ).toHaveLength(1);
});

it("says what was asked beside what came back when they differ", () => {
  const file = {
    id: "f",
    name: "i.png",
    mediaType: "image/png",
    size: 1,
    width: 1024,
    height: 1024,
  };
  expect(sizeWords("333x333", file)).toBe("Asked 333 × 333, got 1024 × 1024");
  expect(sizeWords("1024x1024", file)).toBe("1024 × 1024");
  expect(sizeWords(undefined, file)).toBe("1024 × 1024");
});

it("says a stopped or interrupted result may still be billed", () => {
  const item = { status: "stopped", error: null } as unknown as MediaItem;
  expect(statusWords(item)).toMatch(/may still bill/);
  expect(statusWords({ ...item, status: "interrupted" })).toMatch(/may have billed/);
  expect(
    statusWords({
      ...item,
      status: "failed",
      error: { message: "n: at most 1", param: "n", status: 400 },
    }),
  ).toBe("n: at most 1");
  expect(statusWords({ ...item, status: "done" })).toBeNull();
});

it("sends only what was chosen", () => {
  expect(
    imageBody({
      model: "m",
      prompt: "  a barn ",
      size: null,
      n: 1,
      quality: "",
      background: " ",
      outputFormat: "png",
      references: [],
    }),
  ).toEqual({ model: "m", prompt: "a barn", outputFormat: "png" });
});

it("reads the speech and transcription addresses", () => {
  expect(mediaFromPath("/media/speech")).toEqual({ door: "speech", id: null });
  expect(mediaFromPath("/media/transcription/x1")).toEqual({ door: "transcription", id: "x1" });
});

it("says plainly when the model heard less than the clip, and only then claims anything", () => {
  const item = (heard: number | null, clip: number | null) =>
    ({
      door: "transcription",
      request: {},
      units: { heardSeconds: heard, clipSeconds: clip },
    }) as unknown as MediaItem;
  // Measured: OpenRouter's whisper heard 1.5 s of a 3.1 s MP3.
  expect(heardWords(item(1.525, 3.07))).toEqual({
    text: "The model heard 1.5 s of this 3.1 s clip. Words after that may be missing.",
    short: true,
  });
  // OpenAI counts whole seconds up: 4 heard of 3.07 is the whole clip.
  expect(heardWords(item(4, 3.07))).toEqual({ text: "Clip 3.1 s.", short: false });
  expect(heardWords(item(null, 3.07))).toEqual({ text: "Clip 3.1 s.", short: false });
  expect(heardWords(item(1.5, null))).toBeNull();
});

it("offers mp3 first, as the format every browser plays", () => {
  const model = { formats: ["wav", "opus", "mp3"] } as SpeechModel;
  expect(speechFormats(model)).toEqual(["mp3", "wav", "opus"]);
  expect(speechFormats({ formats: [] as string[] } as SpeechModel)).toEqual(["mp3"]);
});

it("captions each kind of result in its own words", () => {
  const base = { kind: "made", request: {} } as unknown as MediaItem;
  expect(captionOf({ ...base, door: "speech", request: { input: "Hello." } })).toBe("Hello.");
  expect(
    captionOf({ ...base, door: "transcription", request: { name: "a.webm", translate: true } }),
  ).toBe("Translated into English: a.webm");
  expect(captionOf({ ...base, door: "images", kind: "upload", request: { name: "p.png" } })).toBe(
    "Brought in: p.png",
  );
});

it("finds the form field a gateway refusal names", () => {
  expect(fieldOf("output_format")).toBe("outputFormat");
  expect(fieldOf("images[0].image_url")).toBe("references");
  expect(fieldOf("n")).toBe("n");
  expect(fieldOf(null)).toBeNull();
});

it("shows a voice by its name, with the id only where two share a name", () => {
  const eleven = {
    voices: [
      "21m00Tcm4TlvDq8ikWAM",
      "EXAVITQu4vr4xnSDxMaL",
      "pNInz6obpgDQGcFmaJgB",
      "cl0n3dRachel",
    ],
    voiceNames: {
      "21m00Tcm4TlvDq8ikWAM": "Rachel",
      EXAVITQu4vr4xnSDxMaL: "Sarah",
      cl0n3dRachel: "Rachel",
    },
  } as unknown as SpeechModel;
  expect(voiceLabel(eleven, "EXAVITQu4vr4xnSDxMaL")).toBe("Sarah");
  expect(voiceLabel(eleven, "21m00Tcm4TlvDq8ikWAM")).toBe("Rachel (21m00Tcm4TlvDq8ikWAM)");
  expect(voiceLabel(eleven, "cl0n3dRachel")).toBe("Rachel (cl0n3dRachel)");
  // No name: the id is all there is.
  expect(voiceLabel(eleven, "pNInz6obpgDQGcFmaJgB")).toBe("pNInz6obpgDQGcFmaJgB");
  expect(
    voiceLabel({ voices: ["af_heart"], voiceNames: {} } as unknown as SpeechModel, "af_heart"),
  ).toBe("af_heart");
});

it("sends only the local settings typed, as numbers, and gets them back for editing", () => {
  const typed = {
    negativePrompt: "  blurry ",
    steps: "8",
    cfg: "2.5",
    seed: "-1",
    sampler: "",
    scheduler: "karras",
    strength: "",
  };
  expect(localSettings(typed)).toEqual({
    negativePrompt: "blurry",
    steps: 8,
    cfg: 2.5,
    seed: -1,
    scheduler: "karras",
  });
  // A step count that is not whole is not sent: the server would refuse it.
  expect(localSettings({ ...typed, steps: "2.5", negativePrompt: "" })?.steps).toBeUndefined();
  expect(localSettings(localForm(undefined))).toBeUndefined();
  expect(localForm({ steps: 8, seed: 7 })).toMatchObject({ steps: "8", seed: "7", cfg: "" });
  expect(fieldOf("x_eugene_plexus.image.sampler")).toBe("local");
});

it("says the engine's progress in a few words", () => {
  expect(progressWords({ stage: "sampling", step: 3, steps: 20 })).toBe("Sampling: step 3 of 20");
  expect(progressWords({ stage: "vae_decode" })).toBe("Vae decode");
  expect(progressWords({ stage: "queued", queue_position: 2 })).toBe("Waiting: 2 ahead");
});
