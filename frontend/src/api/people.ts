import { api } from './client'
import type { KnownPerson, PersonLink, PersonMemory } from '../types/people'

/** The people she knows (owner only): everyone, what she remembers of one, erase one; the ones she found to be one
 *  person: read, undo one. */
export const peopleApi = {
  everyone: () => api.get<KnownPerson[]>('/memory/everyone'),
  erase: (id: string) => api.delete<void>(`/memory/people/${id}`),
  memories: (id: string) => api.get<PersonMemory[]>(`/memory/people/${id}/memories`),
  links: () => api.get<PersonLink[]>('/memory/person-links'),
  undo: (id: string, reason?: string) => api.post<PersonLink>(`/memory/person-links/${id}/undo`, { reason }),
}
