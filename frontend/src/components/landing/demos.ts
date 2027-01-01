import media from './demo-media.json' with { type: 'json' }

export type DemoItem = {
  id: string
  title: string
  duration: string
  description: string
  videoUrl: string
  thumbnailUrl: string
  transcriptUrl: string
}

const descriptions = [
  { id: 'overview', title: 'Project overview', description: 'What Foreman solves, architecture and engineering decisions.' },
  { id: 'governed-execution', title: 'Governed execution', description: 'Agent invocation, sensitive-tool proposal, human approval and execution.' },
  { id: 'knowledge-base-rag', title: 'Knowledge base & RAG', description: 'Document ingestion, embeddings, retrieval and cited responses.' },
]

export const PROJECT_DEMOS: readonly DemoItem[] = descriptions.map((demo, index) => {
  const recording = media[index]
  const stem = `/assets/demos/${recording.filename.slice(0, -4)}`
  const seconds = Math.round(recording.durationSeconds)
  return {
    ...demo,
    duration: `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`,
    videoUrl: `${stem}.mp4`,
    thumbnailUrl: `${stem}.jpg`,
    transcriptUrl: `${stem}.vtt`,
  }
})
