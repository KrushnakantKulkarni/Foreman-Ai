import { useEffect, useRef } from 'react'
import { gsap } from 'gsap'
import { Link } from 'react-router-dom'
import './Hero.css'

function Hero() {
  const heroRef = useRef<HTMLElement>(null)

  useEffect(() => {
    const root = heroRef.current
    if (!root) return

    const media = gsap.matchMedia(root)
    const select = gsap.utils.selector(root)
    media.add(
      {
        reduce: '(prefers-reduced-motion: reduce)',
        motion: '(prefers-reduced-motion: no-preference)',
      },
      ({ conditions }) => {
        if (conditions?.reduce) return

        gsap.from(select('.foreman-hero__content'), {
          duration: 0.65,
          ease: 'power2.out',
          y: 18,
        })
        gsap.from(select('.foreman-hero__orb'), {
          duration: 0.9,
          ease: 'power2.out',
          opacity: 0,
          scale: 0.94,
          stagger: 0.1,
        })
      },
    )

    return () => {
      media.revert()
    }
  }, [])

  return (
    <section ref={heroRef} className="foreman-hero" aria-labelledby="foreman-hero-heading">
      <div className="foreman-hero__atmosphere" aria-hidden="true">
        <span className="foreman-hero__orb foreman-hero__orb--primary" />
        <span className="foreman-hero__orb foreman-hero__orb--secondary" />
      </div>

      <div className="foreman-hero__content">
        <p className="foreman-hero__badge">Governed AI execution</p>
        <h1 id="foreman-hero-heading" className="foreman-hero__heading">
          <span>Autonomous execution.</span>
          <span>Human control.</span>
          <span>Verifiable evidence.</span>
        </h1>
        <p className="foreman-hero__supporting-copy">
          Foreman coordinates AI agent execution with human authorization at the boundary of
          sensitive actions.
        </p>
        <div className="foreman-hero__actions">
          <Link className="foreman-hero__button foreman-hero__button--primary" to="/request-demo">
            Request Demo
          </Link>
          <a className="foreman-hero__button foreman-hero__button--secondary" href="/#product">
            Explore Product
          </a>
        </div>
      </div>
    </section>
  )
}

export default Hero
