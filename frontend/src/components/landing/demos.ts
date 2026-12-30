export type DemoIconKey = 'overview' | 'execution' | 'rag'

export type DemoItem = {
  id: string
  title: string
  duration: string
  description: string
  icon: DemoIconKey
  /** Approved public video URL. Leave null until explicitly confirmed; renders non-playable Upcoming state. */
  videoUrl: string | null
  /** Optional approved lightweight 16:9 thumbnail path under public/. */
  thumbnailUrl: string | null
  /** Optional approved captions or transcript URL (required when videoUrl is published). */
  transcriptUrl: string | null
}

export const PROJECT_DEMOS: readonly DemoItem[] = [
  {
    id: 'overview',
    title: 'Project overview',
    duration: '2–3 minutes',
    description: 'What Foreman solves, architecture and engineering decisions.',
    icon: 'overview',
    videoUrl: null,
    thumbnailUrl: null,
    transcriptUrl: null,
  },
  {
    id: 'governed-execution',
    title: 'Governed execution',
    duration: '3–5 minutes',
    description: 'Agent invocation, sensitive-tool proposal, human approval and execution.',
    icon: 'execution',
    videoUrl: null,
    thumbnailUrl: null,
    transcriptUrl: null,
  },
  {
    id: 'knowledge-base-rag',
    title: 'Knowledge base & RAG',
    duration: '3–5 minutes',
    description: 'Document ingestion, embeddings, retrieval and cited responses.',
    icon: 'rag',
    videoUrl: null,
    thumbnailUrl: null,
    transcriptUrl: null,
  },
]
