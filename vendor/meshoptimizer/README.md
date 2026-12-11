# meshoptimizer (vendored, simplifier only)

The simplifier of [meshoptimizer](https://github.com/zeux/meshoptimizer) at tag `v1.2`
(`MESHOPTIMIZER_VERSION 1020`), unchanged: `src/simplifier.cpp`, `src/allocator.cpp` and
`src/meshoptimizer.h`. The archive `v1.2.tar.gz` had the sha256
`e40f71b809cdf3361b9a4def85fd44534e8733ce29d4b943c145b76859e4c2b4`. MIT licence, in `LICENSE.md`.

It is the version the spiny morphology pack's prototype was measured with (npm `meshoptimizer` 1.2.0).
`make simplifier` builds `build/libmeshopt_simplifier.so`, which `app/core/spiny_morphology_pack/simplify.py`
loads. Contraction into fused multiply-adds is off, so a build gives the same result on every
machine and the same as the WebAssembly build.
