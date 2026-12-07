"use client";
// The receptionist's open questions, first on the dashboard (redesign spec §8.1).
import { getOpenReviews } from "@/api/calls";
import { useLiveResource } from "@/app/owner/useLiveResource";

import { QuestionCard } from "./QuestionCard";

const REVIEW_TABLES = ["review_items", "calls"] as const;

export function Questions() {
  const { resource, refetch } = useLiveResource(getOpenReviews, REVIEW_TABLES);
  if (resource.status === "loading") return null;
  if (resource.status === "failed") return <p role="alert" className="error">Questions unavailable: {resource.message}</p>;
  const reviews = resource.value;
  if (reviews.length === 0) return null;
  return (
    <section className="questions" aria-labelledby="questions-heading">
      <h2 id="questions-heading" className="questions__title">
        {reviews.length === 1 ? "1 question from your receptionist" : `${reviews.length} questions from your receptionist`}
      </h2>
      <div className="questions__list">
        {reviews.map((review) => (
          <QuestionCard key={review.review_id} review={review} onApplied={refetch} />
        ))}
      </div>
    </section>
  );
}
