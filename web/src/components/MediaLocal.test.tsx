import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { api, post } from "../lib/api";
import type { ImageModel, MediaEvent, MediaItem } from "../lib/media";
import type { Me } from "../lib/types";
import { Media } from "./Media";

// Row 67a-3: a local model's own settings behind a disclosure, and the
// engine's progress on its running card.

vi.mock("../lib/api", () => ({
  api: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
  fileUrl: vi.fn(() => Promise.resolve("blob:x")),
}));

const heard: { handler: ((event: MediaEvent) => void) | null } = { handler: null };
vi.mock("../lib/events", () => ({
  watchStream: (_path: string, handler: (event: MediaEvent) => void) => {
    heard.handler = handler;
    return { close: () => undefined };
  },
}));

const me: Me = { sub: "p-ada", name: "Ada", username: "ada", owner: false, ownerReadsChats: false };
const flux: ImageModel = {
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
  streaming: false,
  local: null,
};
const turbo: ImageModel = {
  ...flux,
  id: "sd-turbo",
  account: "sd-cpp",
  provider: null,
  locality: "local",
  maxReferences: 1,
  streaming: true,
  local: {
    defaults: {
      negativePrompt: "",
      steps: 4,
      cfg: 1,
      sampler: "euler_a",
      scheduler: "discrete",
      strength: 0.75,
      width: 512,
      height: 512,
    },
    samplers: ["euler", "euler_a"],
    schedulers: ["discrete", "karras"],
    loras: true,
    progress: true,
    maxWidth: 2048,
    maxHeight: 2048,
  },
};
const running: MediaItem = {
  id: "m1",
  door: "images",
  kind: "made",
  model: "sd-turbo",
  request: { model: "sd-turbo", prompt: "a red barn", progress: true },
  status: "running",
  createdAt: 2,
  finishedAt: null,
  served: null,
  units: null,
  text: null,
  error: null,
  files: [],
};

function serve(models: ImageModel[], items: MediaItem[] = []) {
  vi.mocked(api).mockImplementation((path: string) =>
    Promise.resolve(
      path === "/api/media/doors"
        ? { doors: { images: { models } } }
        : { items, bytes: items.length * 9 },
    ),
  );
}

const show = () =>
  render(
    <Media
      me={me}
      door="images"
      focus={null}
      person={null}
      onClose={() => undefined}
      onDoor={() => undefined}
      onToChat={() => undefined}
      onTextToChat={() => undefined}
    />,
  );

beforeEach(() => {
  vi.clearAllMocks();
  window.localStorage.clear();
  heard.handler = null;
});

async function choose(id: string) {
  fireEvent.change(await screen.findByTestId("image-model"), { target: { value: id } });
  fireEvent.change(screen.getByTestId("image-prompt"), { target: { value: "a red barn" } });
}

it("offers a local model's settings closed, with the engine's defaults as placeholders", async () => {
  serve([flux, turbo]);
  show();
  await choose("sd-turbo");
  const disclosure = screen.getByTestId("local-settings");
  expect(disclosure).not.toHaveAttribute("open");
  expect(screen.getByLabelText("Steps")).toHaveAttribute("placeholder", "4");
  expect(screen.getByLabelText("Seed")).toHaveAttribute("placeholder", "Random");
  const sampler = screen.getByLabelText("Sampler");
  expect([...sampler.querySelectorAll("option")].map((o) => o.textContent)).toEqual([
    "Engine default (euler_a)",
    "euler",
    "euler_a",
  ]);
  // Strength is for a reference image only.
  expect(screen.queryByLabelText(/How much to change the reference/)).toBeNull();
  fireEvent.change(screen.getByTestId("image-model"), { target: { value: "openrouter/flux" } });
  expect(screen.queryByTestId("local-settings")).toBeNull();
});

it("sends only the settings typed, and asks for progress from a model that streams", async () => {
  serve([turbo]);
  vi.mocked(post).mockResolvedValue(running);
  show();
  await choose("sd-turbo");
  fireEvent.change(screen.getByLabelText("Seed"), { target: { value: "42" } });
  fireEvent.change(screen.getByLabelText("Guidance"), { target: { value: "2.5" } });
  fireEvent.change(screen.getByLabelText("Scheduler"), { target: { value: "karras" } });
  fireEvent.click(screen.getByTestId("make-image"));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("/api/media/images", {
      model: "sd-turbo",
      prompt: "a red barn",
      size: "1024x1024",
      local: { seed: 42, cfg: 2.5, scheduler: "karras" },
      progress: true,
    }),
  );
});

it("sends no local settings to a cloud model", async () => {
  serve([flux]);
  vi.mocked(post).mockResolvedValue({ ...running, model: "openrouter/flux" });
  show();
  await choose("openrouter/flux");
  fireEvent.click(screen.getByTestId("make-image"));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("/api/media/images", {
      model: "openrouter/flux",
      prompt: "a red barn",
      size: "1024x1024",
    }),
  );
});

it("shows the engine's progress and its preview on the running card, until it ends", async () => {
  serve([turbo], [running]);
  show();
  await screen.findByTestId("media-item");
  expect(screen.queryByTestId("image-progress")).toBeNull();
  act(() => {
    heard.handler?.({
      type: "progress",
      id: "m1",
      progress: { stage: "sampling", step: 2, steps: 4 },
    });
    heard.handler?.({ type: "progress", id: "m1", preview: "data:image/png;base64,AAAA" });
  });
  expect(screen.getByText("Sampling: step 2 of 4")).toBeInTheDocument();
  expect(screen.getByRole("progressbar", { name: "Progress" })).toHaveAttribute("value", "2");
  expect(screen.getByAltText("A preview while the image is made")).toHaveAttribute(
    "src",
    "data:image/png;base64,AAAA",
  );
  act(() => {
    heard.handler?.({ type: "media", item: { ...running, status: "failed" } });
  });
  await waitFor(() => expect(screen.queryByTestId("image-progress")).toBeNull());
});

it("puts the settings back and opens them on Edit and send", async () => {
  const kept: MediaItem = {
    ...running,
    status: "done",
    request: { model: "sd-turbo", prompt: "a red barn", local: { steps: 8, seed: 7 } },
  };
  serve([turbo], [kept]);
  show();
  fireEvent.click(await screen.findByRole("button", { name: /Edit and send/ }));
  await waitFor(() => expect(screen.getByLabelText("Steps")).toHaveValue(8));
  expect(screen.getByLabelText("Seed")).toHaveValue(7);
  expect(screen.getByTestId("local-settings")).toHaveAttribute("open");
});
