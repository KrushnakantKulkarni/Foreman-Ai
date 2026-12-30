export type ProfileLinkKey = 'portfolio' | 'linkedin' | 'github' | 'repository' | 'resume' | 'contact'

export type ProfileLink = {
  key: ProfileLinkKey
  label: string
  href: string
  external: boolean
}

export const BUILDER_PROFILE = {
  initials: 'KK',
  name: 'Krushnakant Kulkarni',
  title: 'Backend & GenAI Developer',
  description:
    'Creator of Foreman AI. Building governed AI systems with a focus on reliable execution, security and human oversight.',
  requestDemoHref: 'mailto:kkulkarni4004@gmail.com?subject=Foreman%20AI%20Demo%20Access%20Request',
  /** Only confirmed, valid public destinations belong here. Leave unavailable items null. */
  destinations: {
    portfolio: null as string | null,
    linkedin: null as string | null,
    github: 'https://github.com/KrushnakantKulkarni' as string | null,
    repository: 'https://github.com/KrushnakantKulkarni/Foreman-Ai' as string | null,
    resume: null as string | null,
    contact: 'mailto:kkulkarni4004@gmail.com' as string | null,
  },
} as const

export function confirmedProfileLinks(): ProfileLink[] {
  const specs: Array<{ key: ProfileLinkKey; label: string; external: boolean }> = [
    { key: 'portfolio', label: 'Portfolio', external: true },
    { key: 'linkedin', label: 'LinkedIn', external: true },
    { key: 'github', label: 'GitHub', external: true },
    { key: 'repository', label: 'Repository', external: true },
    { key: 'resume', label: 'Resume', external: true },
    { key: 'contact', label: 'Contact', external: false },
  ]
  const links: ProfileLink[] = []
  for (const spec of specs) {
    const href = BUILDER_PROFILE.destinations[spec.key]
    if (typeof href === 'string' && href.trim().length > 0) {
      links.push({ ...spec, href })
    }
  }
  return links
}
