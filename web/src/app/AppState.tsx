import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { api, ApiError, isAbortError } from "../api/client";
import { DEFAULT_POLLING, type PollingSettings } from "../api/polling";
import type { Project, Session } from "../api/types";

export type AuthStatus = "loading" | "anonymous" | "authenticated";

export interface AppStateValue {
  status: AuthStatus;
  session: Session | null;
  sessionError: Error | null;
  projects: Project[];
  projectsError: Error | null;
  activeProject: Project | null;
  setActiveProjectId: (projectId: string) => void;
  polling: PollingSettings;
  setPolling: (next: Partial<PollingSettings>) => void;
  login: (token: string) => Promise<void>;
  logout: () => Promise<void>;
  hasScope: (scope: string) => boolean;
  isOperator: boolean;
}

const AppStateContext = createContext<AppStateValue | null>(null);

export interface AppProviderProps {
  children: ReactNode;
  /**
   * Test seam: when provided (including `null`) the provider does not call
   * `GET /v1/session` on mount.
   */
  initialSession?: Session | null;
  /** Test seam: when provided the provider does not fetch projects. */
  initialProjects?: Project[];
  initialPolling?: Partial<PollingSettings>;
}

export function AppProvider({
  children,
  initialSession,
  initialProjects,
  initialPolling,
}: AppProviderProps) {
  const [status, setStatus] = useState<AuthStatus>(() => {
    if (initialSession === undefined) return "loading";
    return initialSession ? "authenticated" : "anonymous";
  });
  const [session, setSession] = useState<Session | null>(
    initialSession ?? null,
  );
  const [sessionError, setSessionError] = useState<Error | null>(null);
  const [projects, setProjects] = useState<Project[]>(initialProjects ?? []);
  const [projectsError, setProjectsError] = useState<Error | null>(null);
  const [projectsLoaded, setProjectsLoaded] = useState(
    initialProjects !== undefined,
  );
  const [activeProjectId, setActiveProjectIdState] = useState<string | null>(
    initialProjects?.[0]?.id ?? null,
  );
  const [polling, setPollingState] = useState<PollingSettings>({
    ...DEFAULT_POLLING,
    ...initialPolling,
  });
  const statusRef = useRef<AuthStatus>(status);
  statusRef.current = status;

  // Restore an existing cookie session once on mount.
  useEffect(() => {
    if (initialSession !== undefined) return;
    let cancelled = false;
    const controller = new AbortController();
    api
      .getSession(controller.signal)
      .then((next) => {
        if (cancelled) return;
        setSession(next);
        setStatus("authenticated");
        setSessionError(null);
      })
      .catch((caught: unknown) => {
        if (cancelled || isAbortError(caught)) return;
        setStatus("anonymous");
        if (!(caught instanceof ApiError && caught.status === 401)) {
          setSessionError(caught instanceof Error ? caught : new Error("Session lookup failed."));
        }
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [initialSession]);

  // Load the principal's projects after authentication.
  useEffect(() => {
    if (status !== "authenticated" || projectsLoaded) return;
    let cancelled = false;
    const controller = new AbortController();
    api
      .listProjects({ limit: 100, signal: controller.signal })
      .then((page) => {
        if (cancelled) return;
        setProjects(page.items);
        setProjectsError(null);
        setProjectsLoaded(true);
        setActiveProjectIdState((current) => {
          if (current && page.items.some((item) => item.id === current)) {
            return current;
          }
          return page.items[0]?.id ?? null;
        });
      })
      .catch((caught: unknown) => {
        if (cancelled || isAbortError(caught)) return;
        setProjectsError(
          caught instanceof Error ? caught : new Error("Projects could not be loaded."),
        );
        setProjectsLoaded(true);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [status, projectsLoaded]);

  // A revoked or rotated session returns 401; drop the local session so the
  // protected layout redirects to the login screen.
  useEffect(() => {
    const onExpired = () => {
      if (statusRef.current !== "authenticated") return;
      setSession(null);
      setStatus("anonymous");
      setProjects([]);
      setProjectsError(null);
      setProjectsLoaded(false);
      setActiveProjectIdState(null);
    };
    window.addEventListener("creation:session-expired", onExpired);
    return () =>
      window.removeEventListener("creation:session-expired", onExpired);
  }, []);

  const login = useCallback(async (token: string) => {
    const next = await api.createSession(token);
    setSession(next);
    setSessionError(null);
    setStatus("authenticated");
  }, []);

  const logout = useCallback(async () => {
    try {
      await api.deleteSession();
    } catch {
      // A stale or already-revoked cookie must not trap the user in the app.
    }
    setSession(null);
    setStatus("anonymous");
    setProjects([]);
    setProjectsError(null);
    setProjectsLoaded(false);
    setActiveProjectIdState(null);
  }, []);

  const setActiveProjectId = useCallback((projectId: string) => {
    setActiveProjectIdState(projectId);
  }, []);

  const setPolling = useCallback((next: Partial<PollingSettings>) => {
    setPollingState((current) => ({ ...current, ...next }));
  }, []);

  const hasScope = useCallback(
    (scope: string) => session?.scopes.includes(scope) ?? false,
    [session],
  );

  const activeProject = useMemo(
    () => projects.find((project) => project.id === activeProjectId) ?? null,
    [projects, activeProjectId],
  );

  const value = useMemo<AppStateValue>(
    () => ({
      status,
      session,
      sessionError,
      projects,
      projectsError,
      activeProject,
      setActiveProjectId,
      polling,
      setPolling,
      login,
      logout,
      hasScope,
      isOperator: session?.role === "operator",
    }),
    [
      status,
      session,
      sessionError,
      projects,
      projectsError,
      activeProject,
      setActiveProjectId,
      polling,
      setPolling,
      login,
      logout,
      hasScope,
    ],
  );

  return (
    <AppStateContext.Provider value={value}>
      {children}
    </AppStateContext.Provider>
  );
}

export function useApp(): AppStateValue {
  const value = useContext(AppStateContext);
  if (value === null) {
    throw new Error("useApp must be used inside AppProvider");
  }
  return value;
}
