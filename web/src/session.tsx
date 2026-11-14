import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api, type Me } from "./api";

// Кто вошёл: доступно на любой странице (роль решает, что можно менять для всей группы)
const MeContext = createContext<{ me: Me | null; reload: () => void }>({ me: null, reload: () => undefined });

export function MeProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const reload = useCallback(() => {
    api
      .me()
      .then(setMe)
      .catch(() => setMe({ user: null, public: true, login: "/auth/vk/login" }));
  }, []);
  useEffect(reload, [reload]);
  return <MeContext.Provider value={{ me, reload }}>{children}</MeContext.Provider>;
}

export const useMe = () => useContext(MeContext);

// Ответственный (или сайт только для этого ПК): правит для всех. Участник — у себя
export const useSteward = () => {
  const { me } = useMe();
  return !me?.public || me?.role === "steward";
};

export const loginUrl = (next = window.location.pathname) => `/auth/vk/login?next=${encodeURIComponent(next)}`;
