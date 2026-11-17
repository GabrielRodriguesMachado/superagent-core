import type { LinearCard } from "./api";

export function LinearCards({ cards = [] }: { cards?: LinearCard[] }) {
  return cards.map((card) => {
    const content = (
      <>
        <strong>{card.identifier}</strong>
        {card.read ? (
          <>
            <span>{card.title}</span>
            <span>{card.state}</span>
          </>
        ) : (
          <span>Não consegui ler este card. O pedido seguiu sem ele.</span>
        )}
      </>
    );
    return card.url.startsWith("https://linear.app/") ? (
      <a
        className="conversation-task"
        key={card.identifier}
        href={card.url}
        target="_blank"
        rel="noopener noreferrer"
      >
        {content}
      </a>
    ) : (
      <div className="conversation-task" key={card.identifier}>
        {content}
      </div>
    );
  });
}
