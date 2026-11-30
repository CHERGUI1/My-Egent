# 📐 Mathematical Motion Graphics, Visual Proofs & Sonification Reference

This reference covers the implementation of mathematical animations, topological unrolling proofs, 3D coordinate geometry, and direct parametric sound synthesis.

---

## 1. Topological Unrolling & Archimedes' Method of Exhaustion

### 1.1 Theorem
The area of a circle with radius $r$ is identical to the area of a right triangle with base $2\pi r$ and height $r$:
$$\text{Area} = \int_0^r 2\pi\rho \, d\rho = \left[ \pi \rho^2 \right]_0^r = \pi r^2$$

### 1.2 Unrolling Transformation
Let $\rho \in (0, r]$ represent the radial coordinate of a concentric circular shell.
Each ring has circumference $C(\rho) = 2\pi\rho$.
When split at $\theta = -\pi$ and unrolled continuously over parameter $u \in [0, 1]$:
- Curvature $\kappa(u) = \frac{1 - u}{\rho}$.
- As $u \to 1$, $\kappa \to 0$ (the arc becomes a flat line segment).
- The arc length $s = \rho \theta$ is invariant throughout the transformation.
- The unrolled horizontal segment spans $[-\pi\rho, \pi\rho]$ at vertical position $y = \rho$.

The resulting shape is a symmetric triangle with base $2\pi r$ along the bottom/vertical axis and apex at the origin.

---

## 2. 3D Orthogonal Projections & Euler's Formula

### 2.1 The 3D Helical Manifold
Euler's formula:
$$e^{ix} = \cos(x) + i\sin(x)$$
When parametrized along time/spatial depth axis $x$, forms a 3D helix in $\mathbb{R}^3$:
$$\mathbf{r}(x) = \begin{pmatrix} x \\ \cos(x) \\ \sin(x) \end{pmatrix}$$

### 2.2 Projection Operators
- **Complex Plane Projection ($P_{\text{complex}}$)**:
  $$P_C \mathbf{r}(x) = \begin{pmatrix} \cos(x) \\ \sin(x) \end{pmatrix} \implies \text{Unit Circle Rotation}$$
- **Real-Time Plane Projection ($P_{\text{real}}$)**:
  $$P_{\text{Re}} \mathbf{r}(x) = \begin{pmatrix} x \\ \cos(x) \end{pmatrix} \implies \text{Pure Cosine Wave (Cyan)}$$
- **Imaginary-Time Plane Projection ($P_{\text{imag}}$)**:
  $$P_{\text{Im}} \mathbf{r}(x) = \begin{pmatrix} x \\ \sin(x) \end{pmatrix} \implies \text{Pure Sine Wave (Red)}$$

This proves visually that 2D sine and cosine waves are merely orthogonal shadows of a single 3D circular helix.

---

## 3. Direct Parametric Audio Sonification

### 3.1 The Sonification Formula
Given a polar curve $r = f(\theta)$, where $\theta(t)$ increases at constant or eased angular velocity:
$$\text{Carrier Frequency } f(t) = f_{\text{base}} + k \cdot |r(\theta(t))|$$
$$\text{Instantaneous Phase } \phi(t) = 2\pi \int_0^t f(\tau) \, d\tau$$
$$\text{Audio Signal } s(t) = A(t) \left( 0.8 \sin(\phi(t)) + 0.2 \sin(2\phi(t)) \right)$$

- When $r \to 0$ (the curve passes through the origin): The pitch drops into deep sub-bass.
- When $r = \max$ (petal peaks): The pitch reaches high treble.
- Causality: The animation's geometric expansion directly produces the auditory frequency change.
