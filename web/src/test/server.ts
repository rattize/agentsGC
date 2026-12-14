import { setupServer } from "msw/node";

// No default handlers: every test declares exactly the requests it expects and
// `onUnhandledRequest: "error"` guarantees the suite never reaches the network.
export const server = setupServer();
