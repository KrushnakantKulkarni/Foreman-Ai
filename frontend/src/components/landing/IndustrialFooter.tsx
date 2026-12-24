import { Link } from 'react-router-dom'
import './IndustrialLanding.css'

function IndustrialFooter() {
  return <footer className="industrial-footer"><div className="industrial-container industrial-footer__grid"><div><Link className="industrial-brand" to="/">FOREMAN <span>/ AI</span></Link><p>Governed agent execution for teams that need capability and control in the same room.</p></div><div><b>Explore</b><a href="#playground">Execution room</a><a href="#context">Context retrieval</a><a href="#evidence">Execution history</a></div><div><b>Principles</b><span>Human authorization</span><span>Tenant-scoped context</span><span>Local simulation only</span></div></div><div className="industrial-container industrial-footer__bottom"><span>FOREMAN / AI</span><span>Prototype research surface. No external actions.</span></div></footer>
}

export default IndustrialFooter
