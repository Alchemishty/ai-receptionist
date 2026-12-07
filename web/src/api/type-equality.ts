// Compile-time checks that a zod schema's inferred type is exactly the generated API type.

/** true only when A and B are the same type (optionality and readonly included). */
export type Equal<A, B> =
  (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B ? 1 : 2 ? true : false;

/** Fails to compile unless T is true. */
export type Assert<T extends true> = T;
