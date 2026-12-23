"""Patchwork's own images for jobs (https://github.com/patchworklabsorg/base-images): what the job form offers first.

Each `latest` moves every week to a build with the week's security updates, and only to a version that ran on a GPU. The
CUDA version is in the image's settings, where `krater.services.image_checks` reads it."""

from __future__ import annotations

PYTORCH = "ghcr.io/patchworklabsorg/pytorch:latest"
JAX = "ghcr.io/patchworklabsorg/jax:latest"
CUDA = "ghcr.io/patchworklabsorg/cuda:latest"
#: (what it has, its name), in the order of the job form.
BASE_IMAGES = (("PyTorch", PYTORCH), ("JAX", JAX), ("CUDA and Python", CUDA))

__all__ = ["BASE_IMAGES", "CUDA", "JAX", "PYTORCH"]
