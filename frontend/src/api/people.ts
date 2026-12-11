import { api } from './client'
import type { KnownPerson, PersonLink, PersonLookingBack, PersonMemory } from '../types/people'

/** The people she knows (owner only): everyone, what she remembers of one, erase one; the ones she found to be one
 *  person: read, undo one. */
export const peopleApi = {
  everyone: () => api.get<KnownPerson[]>('/memory/everyone'),
  erase: (id: string) => api.delete<void>(`/memory/people/${id}`),
  memories: (id: string) => api.get<PersonMemory[]>(`/memory/people/${id}/memories`),
  /** Erase one memory she keeps about herself (her own row only). */
  eraseHerMemory: (selfId: string, memoryId: string) =>
    api.delete<void>(`/memory/people/${selfId}/memories/${memoryId}`),
  /** What she's still trying to understand about them and her looks back that covered them (your id for you). */
  lookingBack: (id: string) => api.get<PersonLookingBack>(`/memory/people/${id}/looking-back`),
  links: () => api.get<PersonLink[]>('/memory/person-links'),
  undo: (id: string, reason?: string) => api.post<PersonLink>(`/memory/person-links/${id}/undo`, { reason }),
}
