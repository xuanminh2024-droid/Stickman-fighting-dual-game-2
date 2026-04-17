"""Realistic AI controller for the enemy stickman.

The original AI simply walked toward the player every frame and rolled a 10%
random chance to attack, which caused two issues that were easy to observe in
game:

1.  It "stuck" to the player.  Because the AI only checked
    ``player.x < enemy.x`` / ``player.x > enemy.x`` it would flip direction
    every frame once the two characters overlapped and visibly jitter in
    place.
2.  The attacks fired at random moments regardless of distance, so most of
    them connected with empty air while the enemy was still running.

This rewrite keeps the public surface small (``AIController(enemy)`` +
``update(player)``) but drives the enemy through a light-weight state
machine that tries to look like a real opponent:

* ``APPROACH`` - close the distance while the player is out of reach.
* ``ATTACK``   - stop, face the player and commit to a punch or a kick
                  depending on range; respects the attack cooldown so the
                  enemy no longer mashes buttons.
* ``RETREAT``  - briefly back away after landing a hit, or when the player
                  is mid-attack and already inside our personal space.
* ``HESITATE`` - short random pauses between decisions so movement has a
                  human-like rhythm instead of being frame-perfect.

The controller only expresses *intent* (setting ``vx``, ``facing_right``,
triggering an attack or a jump).  Physics (gravity, ground collision,
attack-duration timers) stay in the owning entity so this module works both
with the rich :class:`Enemy` sprite defined in :mod:`game` and with the
minimal :class:`Enemy` class in :mod:`entities.enemy` used by unit tests.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Optional


# --- Tunables -------------------------------------------------------------
# Distances are measured center-to-center in pixels.  They were picked to
# line up with ``Enemy.get_attack_rect`` (punch reach ~24px, kick reach
# ~40px) plus the combined body half-widths (~40px).
PUNCH_RANGE = 58          # ideal distance for a punch
KICK_RANGE = 78           # maximum strike range - inside this we attack
TOO_CLOSE = 34            # overlapping - back off first

# Speeds.  The enemy sprite used to hard-code ``vx = +/-2``; the AI now owns
# the number and slows down when it is almost in range so the stickman
# eases into its attack instead of sliding past the player.
WALK_SPEED = 2.2
APPROACH_SPEED = 2.8
RETREAT_SPEED = 2.4

# Timings are in milliseconds.  ``ATTACK_COOLDOWN`` used to be non-existent
# which is why the old AI swung wildly; we now gate every attack through it.
REACTION_MS = 140         # delay before reacting to a state change
ATTACK_COOLDOWN_MS = 650
RETREAT_MS = 280
HESITATE_MIN_MS = 160
HESITATE_MAX_MS = 420
JUMP_COOLDOWN_MS = 1400


# --- States ---------------------------------------------------------------
APPROACH = "approach"
ATTACK = "attack"
RETREAT = "retreat"
HESITATE = "hesitate"


def _now_ms() -> int:
    """Return a monotonic millisecond timestamp.

    ``pygame.time.get_ticks`` is preferred when pygame is initialised so the
    AI clock stays in sync with the rest of the game.  Falling back to
    :func:`time.monotonic` keeps the module importable (and testable) in a
    plain Python environment.
    """

    try:
        import pygame

        if pygame.get_init():
            return pygame.time.get_ticks()
    except Exception:
        pass
    import time

    return int(time.monotonic() * 1000)


@dataclass
class AIController:
    """State-machine driven controller for an enemy stickman."""

    enemy: Any
    state: str = APPROACH
    state_until: int = 0
    last_attack_ms: int = -ATTACK_COOLDOWN_MS
    last_jump_ms: int = -JUMP_COOLDOWN_MS
    next_decision_ms: int = 0
    rng: random.Random = field(default_factory=random.Random)

    # ------------------------------------------------------------------ API
    def update(self, player) -> None:
        """Tick the AI once per frame.

        ``player`` is any object with a ``rect`` (pygame.Rect-like) and
        optional ``attacking``/``attack_type`` flags.  The controller is a
        no-op when the enemy is already dead.
        """

        if not self._is_alive():
            self._stop()
            return

        now = _now_ms()
        dx, adx = self._distance_to(player)
        self._face(dx)

        # Pick (or refresh) a state.  Reaction time means we do not change
        # our mind every single frame, which was what made the old AI look
        # robotic and jittery.
        if now >= self.next_decision_ms:
            self._choose_state(now, adx, player)
            self.next_decision_ms = now + REACTION_MS

        # Execute the current state.  ``state_until`` lets states like
        # RETREAT run for a fixed duration before the next choice.
        if self.state == APPROACH:
            self._do_approach(now, dx, adx, player)
        elif self.state == ATTACK:
            self._do_attack(now, dx, adx, player)
        elif self.state == RETREAT:
            self._do_retreat(now, dx)
        else:  # HESITATE
            self._do_hesitate(now)

    # -------------------------------------------------------------- helpers
    def _is_alive(self) -> bool:
        hp = getattr(self.enemy, "hp", None)
        if hp is None:
            hp = getattr(self.enemy, "health", 1)
        return hp > 0

    def _distance_to(self, player):
        erect = self.enemy.rect
        prect = player.rect
        dx = prect.centerx - erect.centerx
        return dx, abs(dx)

    def _face(self, dx: int) -> None:
        # Do not flip while mid-attack: turning around during a swing looks
        # unnatural and also lets the hitbox slide off the target.
        if getattr(self.enemy, "attacking", False):
            return
        if dx > 1:
            self.enemy.facing_right = True
        elif dx < -1:
            self.enemy.facing_right = False

    def _stop(self) -> None:
        if hasattr(self.enemy, "vx"):
            self.enemy.vx = 0

    def _set_vx(self, value: float) -> None:
        if hasattr(self.enemy, "vx"):
            self.enemy.vx = value

    # ------------------------------------------------------------ decisions
    def _choose_state(self, now: int, adx: int, player) -> None:
        # Finish out timed states before picking a new one.
        if self.state in (RETREAT, HESITATE) and now < self.state_until:
            return

        player_attacking = bool(getattr(player, "attacking", False))

        if adx < TOO_CLOSE:
            # We are overlapping the player - always peel off a little.
            self._enter_retreat(now)
            return

        if player_attacking and adx < KICK_RANGE:
            # Player just threw a strike in our face: dodge by retreating
            # and occasionally jumping over it.
            self._enter_retreat(now)
            if self._can_jump(now) and self.rng.random() < 0.35:
                self._jump(now)
            return

        if adx <= KICK_RANGE:
            # Inside strike range.  Commit if the cooldown is up, otherwise
            # take a short beat so we do not flail during the cooldown.
            if self._attack_ready(now):
                self.state = ATTACK
            else:
                self._enter_hesitate(now)
            return

        # Out of attack range - close the distance.  Occasionally hop so
        # the enemy does not look like it is on rails.
        self.state = APPROACH
        if self._can_jump(now) and adx > 180 and self.rng.random() < 0.015:
            self._jump(now)

    # ----------------------------------------------------------- behaviours
    def _do_approach(self, now: int, dx: int, adx: int, player) -> None:
        # Ease in: full sprint while far away, walking speed once the
        # player is within ~2x strike range so we do not slide past.
        if adx > 140:
            speed = APPROACH_SPEED
        elif adx > KICK_RANGE:
            speed = WALK_SPEED
        else:
            speed = 0  # in range - let the ATTACK state take over
        direction = 1 if dx > 0 else -1
        self._set_vx(direction * speed)

    def _do_attack(self, now: int, dx: int, adx: int, player) -> None:
        self._stop()
        if not self._attack_ready(now):
            # Cooldown kicked in after we committed - wait patiently.
            self._enter_hesitate(now)
            return

        # Use kicks at longer range (they reach further) and punches up
        # close (faster recovery).  The enemy entity is responsible for
        # running the actual swing; we just ask it to start one.
        if adx > PUNCH_RANGE + 4:
            kind = "kick"
        elif adx < TOO_CLOSE + 8:
            # Too close to wind up a good swing - reposition first.
            self._enter_retreat(now)
            return
        else:
            kind = "punch" if self.rng.random() < 0.65 else "kick"

        if self._trigger_attack(kind):
            self.last_attack_ms = now
            # After swinging, hang back briefly instead of stepping through
            # the player model.
            self._enter_retreat(now, duration=RETREAT_MS // 2)

    def _do_retreat(self, now: int, dx: int) -> None:
        if now >= self.state_until:
            self._enter_hesitate(now)
            return
        direction = -1 if dx > 0 else 1  # away from the player
        self._set_vx(direction * RETREAT_SPEED)

    def _do_hesitate(self, now: int) -> None:
        self._stop()
        if now >= self.state_until:
            # Re-evaluate immediately on the next tick.
            self.next_decision_ms = now

    def _enter_retreat(self, now: int, duration: int = RETREAT_MS) -> None:
        self.state = RETREAT
        self.state_until = now + duration

    def _enter_hesitate(self, now: int) -> None:
        self.state = HESITATE
        self.state_until = now + self.rng.randint(HESITATE_MIN_MS, HESITATE_MAX_MS)

    # ----------------------------------------------------------- primitives
    def _attack_ready(self, now: int) -> bool:
        if getattr(self.enemy, "attacking", False):
            return False
        return now - self.last_attack_ms >= ATTACK_COOLDOWN_MS

    def _trigger_attack(self, kind: str) -> bool:
        """Ask the enemy to start an attack.

        Supports several entity shapes:

        * An entity exposing ``start_attack(kind)``.
        * The in-game :class:`Enemy` sprite which uses ``attacking`` /
          ``attack_type`` / ``attack_end_timer``.
        * A minimal test stub with just an ``attack()`` method.
        """

        if hasattr(self.enemy, "start_attack"):
            self.enemy.start_attack(kind)
            return True

        if hasattr(self.enemy, "attack_end_timer"):
            now = _now_ms()
            self.enemy.attacking = True
            self.enemy.attack_type = kind
            self.enemy.attack_end_timer = now + (220 if kind == "punch" else 260)
            if hasattr(self.enemy, "last_action_time"):
                self.enemy.last_action_time = now
            return True

        if hasattr(self.enemy, "attack"):
            self.enemy.attack()
            return True

        return False

    def _can_jump(self, now: int) -> bool:
        if not getattr(self.enemy, "on_ground", False):
            return False
        return now - self.last_jump_ms >= JUMP_COOLDOWN_MS

    def _jump(self, now: int) -> None:
        jumped = False
        if hasattr(self.enemy, "jump"):
            self.enemy.jump()
            jumped = True
        elif hasattr(self.enemy, "vy") and getattr(self.enemy, "on_ground", False):
            self.enemy.vy = -11
            self.enemy.on_ground = False
            jumped = True
        if jumped:
            self.last_jump_ms = now


__all__ = ["AIController"]
